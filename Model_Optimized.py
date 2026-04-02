"""
模型工程模組（融合優化版 v2）
重點保留：
  ● PowerTransformer (Yeo-Johnson) 預處理優化數據分佈
  ● Lasso + VarianceThreshold 特徵選擇（在模型端二次篩選）
  ● Stacking 整合架構（RF + GB + Lasso + SVR + XGB + CatBoost → LightGBM）
  ● Attention-LSTM 深度學習架構
  ● Optuna 超參數自動化優化
  ● 多日預測（Day 1~5）
  ● GPU 自動偵測（不可用時自動切回 CPU）
"""

import os
import sys
import time
import random
import warnings
import logging
from typing import Tuple, List, Dict, Optional

import pandas as pd
import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import seaborn as sns
from tqdm import tqdm

import optuna
import joblib

from sklearn.pipeline import Pipeline
from sklearn.compose import ColumnTransformer
from sklearn.preprocessing import StandardScaler, PowerTransformer, RobustScaler, OneHotEncoder
from sklearn.model_selection import (
    KFold, StratifiedKFold, cross_val_score, train_test_split
)
from sklearn.metrics import (
    mean_squared_error, r2_score, mean_absolute_error, mean_absolute_percentage_error,
    accuracy_score, precision_recall_fscore_support, confusion_matrix
)
from sklearn.feature_selection import VarianceThreshold
from sklearn.linear_model import Lasso
from sklearn.ensemble import (
    RandomForestRegressor, RandomForestClassifier,
    GradientBoostingRegressor, StackingRegressor
)
from sklearn.svm import SVR

from lightgbm import LGBMRegressor, LGBMClassifier
from xgboost import XGBRegressor, XGBClassifier
from catboost import CatBoostRegressor, CatBoostClassifier

import tensorflow as tf
from tensorflow.keras.models import Model
from tensorflow.keras.layers import (
    Input, LSTM, Dense, Dropout, Layer,
    Permute, Multiply, Flatten, RepeatVector, Lambda
)
from tensorflow.keras.callbacks import EarlyStopping
from tensorflow.keras.optimizers import Adam

warnings.filterwarnings('ignore', category=UserWarning)

# ============================================================
# 全域設定
# ============================================================

SEED = 42
N_OPTUNA_TRIALS = 50
TRAIN_RATIO = 0.7
N_CV_SPLITS = 5
PREDICTION_DAYS = range(1, 6)  # 預測未來 1~5 天

# 任務模式：'regression' 或 'classification'
TASK_MODE = 'regression'  # <-- 請依需求修改

# GPU 設定
USE_GPU = False  # <-- 請依需求修改

# Attention-LSTM 參數
LSTM_EPOCHS = 50
LSTM_BATCH_SIZE = 32
LSTM_UNITS = 64

# 檔案設定
INPUT_FILE = 'NewData1.csv'
LOG_FILE = 'model_training.log'


def set_seed(seed: int = SEED):
    np.random.seed(seed)
    random.seed(seed)
    tf.random.set_seed(seed)

set_seed()

# ============================================================
# 日誌 & 繪圖設定
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(LOG_FILE, encoding='utf-8'),
        logging.StreamHandler(sys.stdout)
    ],
    force=True
)

plt.rcParams['font.sans-serif'] = ['Microsoft JhengHei']
plt.rcParams['axes.unicode_minus'] = False


# ============================================================
# GPU 偵測
# ============================================================

def detect_gpu_availability() -> dict:
    """偵測 GPU 是否可用，回傳各框架的 GPU 參數。"""
    gpu_params = {'lightgbm': {}, 'xgboost': {}, 'catboost': {}}

    if not USE_GPU:
        logging.info("GPU 已停用，使用 CPU。")
        return gpu_params

    try:
        test_lgbm = LGBMRegressor(device='gpu', n_estimators=1, verbose=-1)
        test_lgbm.fit(np.array([[0]]), np.array([0]))
        gpu_params['lightgbm'] = {'device': 'gpu'}
        logging.info("LightGBM GPU 可用。")
    except Exception:
        logging.info("LightGBM GPU 不可用。")

    try:
        test_xgb = XGBRegressor(tree_method='gpu_hist', gpu_id=0, n_estimators=1, verbosity=0)
        test_xgb.fit(np.array([[0]]), np.array([0]))
        gpu_params['xgboost'] = {'tree_method': 'gpu_hist', 'gpu_id': 0}
        logging.info("XGBoost GPU 可用。")
    except Exception:
        gpu_params['xgboost'] = {'tree_method': 'hist'}
        logging.info("XGBoost GPU 不可用。")

    try:
        test_cat = CatBoostRegressor(task_type='GPU', devices='0', iterations=1, verbose=0)
        test_cat.fit(np.array([[0]]), np.array([0]))
        gpu_params['catboost'] = {'task_type': 'GPU', 'devices': '0'}
        logging.info("CatBoost GPU 可用。")
    except Exception:
        logging.info("CatBoost GPU 不可用。")

    # TensorFlow GPU
    gpus = tf.config.list_physical_devices('GPU')
    if gpus:
        logging.info(f"TensorFlow 偵測到 {len(gpus)} 個 GPU。")
    else:
        logging.info("TensorFlow 未偵測到 GPU，LSTM 使用 CPU。")

    return gpu_params


# ============================================================
# Attention-LSTM 架構
# ============================================================

class AttentionLayer(Layer):
    """自訂 Attention 層：對 LSTM 的時間步輸出做加權。"""

    def __init__(self, **kwargs):
        super(AttentionLayer, self).__init__(**kwargs)

    def build(self, input_shape):
        # input_shape = (batch_size, time_steps, features)
        self.W = self.add_weight(
            name='attention_weight',
            shape=(input_shape[-1], input_shape[-1]),
            initializer='glorot_uniform',
            trainable=True
        )
        self.b = self.add_weight(
            name='attention_bias',
            shape=(input_shape[-1],),
            initializer='zeros',
            trainable=True
        )
        self.u = self.add_weight(
            name='attention_context',
            shape=(input_shape[-1], 1),
            initializer='glorot_uniform',
            trainable=True
        )
        super(AttentionLayer, self).build(input_shape)

    def call(self, x):
        # x shape: (batch_size, time_steps, features)
        # 計算注意力分數
        score = tf.nn.tanh(tf.tensordot(x, self.W, axes=1) + self.b)
        attention_weights = tf.nn.softmax(tf.tensordot(score, self.u, axes=1), axis=1)
        # 加權求和
        context_vector = tf.reduce_sum(x * attention_weights, axis=1)
        return context_vector

    def get_config(self):
        return super(AttentionLayer, self).get_config()


def build_attention_lstm_model(input_dim: int, lstm_units: int = LSTM_UNITS) -> Model:
    """
    建立 Attention-LSTM 模型。
    架構：LSTM (return_sequences) → Attention → Dense → Output
    """
    inputs = Input(shape=(1, input_dim))

    # 第一層 LSTM（回傳所有時間步的輸出）
    lstm_out = LSTM(lstm_units, activation='relu', return_sequences=True)(inputs)
    lstm_out = Dropout(0.2)(lstm_out)

    # 第二層 LSTM
    lstm_out2 = LSTM(lstm_units, activation='relu', return_sequences=True)(lstm_out)
    lstm_out2 = Dropout(0.2)(lstm_out2)

    # Attention 層
    attention_out = AttentionLayer()(lstm_out2)

    # 全連接層
    dense_out = Dense(32, activation='relu')(attention_out)
    dense_out = Dropout(0.1)(dense_out)
    output = Dense(1, activation='linear')(dense_out)

    model = Model(inputs=inputs, outputs=output)
    model.compile(optimizer=Adam(learning_rate=0.001), loss='mse', metrics=['mae'])

    logging.info(f"Attention-LSTM 模型已建立，input_dim={input_dim}, lstm_units={lstm_units}。")
    return model


def train_attention_lstm(
    X_train_scaled: np.ndarray,
    y_train: np.ndarray,
    X_test_scaled: np.ndarray,
    y_test: np.ndarray,
    input_dim: int
) -> dict:
    """
    訓練 Attention-LSTM 並回傳評估指標。
    """
    try:
        # Reshape: [samples, 1, features]
        X_train_3d = X_train_scaled.reshape((X_train_scaled.shape[0], 1, input_dim))
        X_test_3d = X_test_scaled.reshape((X_test_scaled.shape[0], 1, input_dim))

        model = build_attention_lstm_model(input_dim)

        early_stop = EarlyStopping(monitor='val_loss', patience=10, restore_best_weights=True)

        model.fit(
            X_train_3d, y_train,
            validation_split=0.15,
            epochs=LSTM_EPOCHS,
            batch_size=LSTM_BATCH_SIZE,
            callbacks=[early_stop],
            verbose=0
        )

        y_pred = model.predict(X_test_3d, verbose=0).flatten()

        mse = mean_squared_error(y_test, y_pred)
        rmse = np.sqrt(mse)
        mae = mean_absolute_error(y_test, y_pred)
        r2 = r2_score(y_test, y_pred)

        logging.info(f"Attention-LSTM - MSE={mse:.4f}, RMSE={rmse:.4f}, MAE={mae:.4f}, R²={r2:.4f}")
        return {'MSE': mse, 'RMSE': rmse, 'MAE': mae, 'R2': r2, 'model': model, 'y_pred': y_pred}

    except Exception as e:
        logging.error(f"Attention-LSTM 訓練失敗：{e}")
        return None


# ============================================================
# Lasso + VarianceThreshold 特徵選擇（模型端二次篩選）
# ============================================================

def select_features_at_model_stage(X: pd.DataFrame, y: pd.Series) -> list:
    """
    ★ 模型端特徵選擇：VarianceThreshold → Lasso → RandomForest。
    與特徵工程端的篩選互補。
    """
    try:
        logging.info("模型端：開始 VarianceThreshold + Lasso + RF 特徵選擇。")

        numeric_features = X.select_dtypes(include=[np.number]).columns.tolist()
        if not numeric_features:
            return X.columns.tolist()

        X_num = X[numeric_features].fillna(0)
        y_clean = y.fillna(0)

        # VarianceThreshold
        var_thresh = VarianceThreshold(threshold=0.1)
        X_var = var_thresh.fit_transform(X_num)
        features_var = [f for f, s in zip(numeric_features, var_thresh.get_support()) if s]
        logging.info(f"VarianceThreshold 後：{len(features_var)} 個特徵。")

        # Lasso
        lasso = Lasso(alpha=0.01, random_state=SEED, max_iter=100000)
        lasso.fit(X_var, y_clean)
        features_lasso = [f for f, c in zip(features_var, lasso.coef_) if c != 0]
        logging.info(f"Lasso 篩選：{len(features_lasso)} 個特徵。")

        # RandomForest
        rf = RandomForestRegressor(n_estimators=100, random_state=SEED, n_jobs=-1)
        rf.fit(X_var, y_clean)
        features_rf = [f for f, imp in zip(features_var, rf.feature_importances_) if imp > 0.001]
        logging.info(f"RandomForest 篩選：{len(features_rf)} 個特徵。")

        # 聯集
        combined = list(set(features_lasso + features_rf))

        # 加回類別型特徵
        cat_features = X.select_dtypes(include=['object', 'category']).columns.tolist()
        combined.extend(cat_features)

        logging.info(f"模型端篩選完成，最終特徵數：{len(combined)}")
        return combined

    except Exception as e:
        logging.error(f"模型端特徵選擇失敗：{e}")
        return X.columns.tolist()


# ============================================================
# Stacking 整合架構
# ============================================================

def build_stacking_regressor(gpu_params: dict) -> StackingRegressor:
    """
    ★ 建立 Stacking 回歸模型：
    基礎學習器：RF + GradientBoosting + Lasso + SVR + XGBoost + CatBoost
    最終學習器：LightGBM
    """
    stacking = StackingRegressor(
        estimators=[
            ('rf', RandomForestRegressor(n_estimators=100, random_state=SEED)),
            ('gb', GradientBoostingRegressor(n_estimators=100, random_state=SEED)),
            ('lasso', Lasso(alpha=0.5, random_state=SEED, max_iter=5000, tol=1e-4)),
            ('svr', SVR()),
            ('xgb', XGBRegressor(random_state=SEED, verbosity=0, **gpu_params.get('xgboost', {}))),
            ('cat', CatBoostRegressor(random_state=SEED, verbose=0, **gpu_params.get('catboost', {})))
        ],
        final_estimator=LGBMRegressor(random_state=SEED, verbosity=-1, **gpu_params.get('lightgbm', {})),
        passthrough=True,
        cv=5
    )
    logging.info("Stacking 回歸模型已建立（RF + GB + Lasso + SVR + XGB + CatBoost → LightGBM）。")
    return stacking


# ============================================================
# 工具函式
# ============================================================

def check_data_quality(df, stage):
    logging.info(f"===== {stage} =====")
    logging.info(f"資料集大小：{df.shape}")
    logging.info(f"NaN 總數：{df.isna().sum().sum()}")
    logging.info(f"INF 總數：{df.isin([np.inf, -np.inf]).sum().sum()}")


def price_to_label(price_change):
    if pd.isna(price_change):
        return np.nan
    if price_change > 0:
        return 2
    elif price_change < 0:
        return 1
    return 0


# ============================================================
# 繪圖函式
# ============================================================

def plot_prediction_scatter(y_true, y_pred, title, save_path):
    plt.figure(figsize=(10, 6))
    plt.scatter(y_true, y_pred, alpha=0.3)
    plt.plot([y_true.min(), y_true.max()], [y_true.min(), y_true.max()], 'r--')
    plt.xlabel('實際值')
    plt.ylabel('預測值')
    plt.title(title)
    plt.tight_layout()
    plt.savefig(save_path, dpi=300)
    plt.close()


def plot_confusion_mat(cm, title, save_path):
    plt.figure(figsize=(8, 6))
    sns.heatmap(cm, annot=True, fmt='d', cmap='Blues')
    plt.title(title)
    plt.ylabel('實際類別')
    plt.xlabel('預測類別')
    plt.tight_layout()
    plt.savefig(save_path, dpi=300)
    plt.close()


def plot_feature_importance(importances, feature_names, title, save_path, top_n=20):
    total = np.sum(importances)
    fi_df = pd.DataFrame({
        'Feature': feature_names,
        'Importance': importances,
        'Pct': (importances / total * 100) if total > 0 else importances
    }).sort_values('Importance', ascending=False)

    plt.figure(figsize=(12, 10))
    sns.barplot(x='Pct', y='Feature', data=fi_df.head(top_n), palette='viridis')
    plt.title(title)
    plt.xlabel('重要性占比 (%)')
    plt.tight_layout()
    plt.savefig(save_path, dpi=300)
    plt.close()

    fi_df.to_csv(save_path.replace('.png', '.csv'), index=False)


def interpret_with_shap(model, X_transformed, feature_names, save_path):
    try:
        import shap
        explainer = shap.Explainer(model, X_transformed, check_additivity=False)
        shap_values = explainer(X_transformed)
        plt.figure(figsize=(10, 8))
        shap.summary_plot(shap_values, X_transformed, feature_names=feature_names, show=False)
        plt.tight_layout()
        plt.savefig(save_path, dpi=300)
        plt.close()
        logging.info(f"SHAP 圖已儲存：{save_path}")
    except Exception as e:
        logging.warning(f"SHAP 解釋失敗：{e}，改用特徵重要性。")
        if hasattr(model, 'feature_importances_'):
            plot_feature_importance(
                model.feature_importances_, feature_names,
                'Feature Importances (fallback)',
                save_path.replace('SHAP', 'FeatureImportance')
            )


# ============================================================
# 評估函式
# ============================================================

def evaluate_regression(y_true, y_pred, label=''):
    mse = mean_squared_error(y_true, y_pred)
    rmse = np.sqrt(mse)
    mae = mean_absolute_error(y_true, y_pred)
    mape = mean_absolute_percentage_error(y_true, y_pred)
    r2 = r2_score(y_true, y_pred)
    logging.info(f"{label} MSE={mse:.4f}, RMSE={rmse:.4f}, MAE={mae:.4f}, MAPE={mape:.4f}, R²={r2:.4f}")
    return {'MSE': mse, 'RMSE': rmse, 'MAE': mae, 'MAPE': mape, 'R2': r2}


def evaluate_classification(y_true, y_pred, label=''):
    acc = accuracy_score(y_true, y_pred)
    prec, rec, f1, _ = precision_recall_fscore_support(y_true, y_pred, average='weighted')
    cm = confusion_matrix(y_true, y_pred)
    logging.info(f"{label} Accuracy={acc:.4f}, Precision={prec:.4f}, Recall={rec:.4f}, F1={f1:.4f}")
    return {'Accuracy': acc, 'Precision': prec, 'Recall': rec, 'F1': f1, 'ConfusionMatrix': cm}


# ============================================================
# Optuna 目標函式
# ============================================================

def create_optuna_objective_regression(X_train, y_train, preprocessor, gpu_params):
    def objective(trial):
        params = {
            'num_leaves': trial.suggest_int('num_leaves', 20, 150),
            'learning_rate': trial.suggest_float('learning_rate', 1e-3, 0.1, log=True),
            'n_estimators': trial.suggest_int('n_estimators', 50, 300),
            'max_depth': trial.suggest_int('max_depth', 3, 15),
            'min_child_samples': trial.suggest_int('min_child_samples', 5, 100),
            'subsample': trial.suggest_float('subsample', 0.5, 1.0),
            'colsample_bytree': trial.suggest_float('colsample_bytree', 0.5, 1.0),
            'reg_alpha': trial.suggest_float('reg_alpha', 1e-8, 10.0, log=True),
            'reg_lambda': trial.suggest_float('reg_lambda', 1e-8, 10.0, log=True),
            'random_state': SEED,
            'verbosity': -1,
            **gpu_params.get('lightgbm', {})
        }
        model = LGBMRegressor(**params)
        pipeline = Pipeline(steps=[
            ('preprocessor', preprocessor),
            ('regressor', model)
        ])
        score = cross_val_score(
            pipeline, X_train, y_train,
            cv=KFold(n_splits=N_CV_SPLITS, shuffle=True, random_state=SEED),
            scoring='neg_mean_squared_error', n_jobs=1
        ).mean()
        return -score
    return objective


def create_optuna_objective_classification(X_train, y_train, preprocessor, gpu_params):
    def objective(trial):
        model_type = trial.suggest_categorical('model_type', ['LightGBM', 'XGBoost', 'CatBoost'])

        if model_type == 'LightGBM':
            model = LGBMClassifier(
                objective='multiclass', num_class=3, verbosity=-1,
                n_estimators=trial.suggest_int('lgbm_n_est', 50, 1000),
                num_leaves=trial.suggest_int('lgbm_leaves', 20, 300),
                learning_rate=trial.suggest_float('lgbm_lr', 1e-4, 0.1, log=True),
                colsample_bytree=trial.suggest_float('lgbm_col', 0.6, 1.0),
                subsample=trial.suggest_float('lgbm_sub', 0.6, 1.0),
                min_child_samples=trial.suggest_int('lgbm_child', 5, 100),
                random_state=SEED, **gpu_params.get('lightgbm', {})
            )
        elif model_type == 'XGBoost':
            model = XGBClassifier(
                objective='multi:softprob', num_class=3,
                max_depth=trial.suggest_int('xgb_depth', 3, 12),
                learning_rate=trial.suggest_float('xgb_lr', 1e-4, 0.1, log=True),
                n_estimators=trial.suggest_int('xgb_n_est', 50, 1000),
                subsample=trial.suggest_float('xgb_sub', 0.6, 1.0),
                colsample_bytree=trial.suggest_float('xgb_col', 0.6, 1.0),
                eval_metric='mlogloss', random_state=SEED, verbosity=0,
                **gpu_params.get('xgboost', {})
            )
        else:
            model = CatBoostClassifier(
                loss_function='MultiClass', classes_count=3,
                iterations=trial.suggest_int('cat_iter', 50, 1000),
                depth=trial.suggest_int('cat_depth', 4, 10),
                learning_rate=trial.suggest_float('cat_lr', 1e-4, 0.1, log=True),
                l2_leaf_reg=trial.suggest_float('cat_l2', 1e-5, 10.0, log=True),
                random_state=SEED, verbose=0, **gpu_params.get('catboost', {})
            )

        skf = StratifiedKFold(n_splits=3, shuffle=True, random_state=SEED)
        scores = []
        for train_idx, val_idx in skf.split(X_train, y_train):
            Xt, Xv = X_train.iloc[train_idx], X_train.iloc[val_idx]
            yt, yv = y_train.iloc[train_idx], y_train.iloc[val_idx]
            try:
                model.fit(Xt, yt)
                scores.append(accuracy_score(yv, model.predict(Xv)))
            except Exception:
                return float('inf')
        return -np.mean(scores) if scores else float('inf')
    return objective


# ============================================================
# 多模型比較（含 Stacking + Attention-LSTM）
# ============================================================

def compare_all_regression_models(
    X_train, y_train, X_test, y_test,
    preprocessor, gpu_params
) -> dict:
    """
    ★ 比較所有迴歸模型，包含：
    LightGBM / XGBoost / CatBoost / RF / GradientBoosting / SVR /
    StackingRegressor / Attention-LSTM
    """
    results = {}

    # --- 樹模型 ---
    tree_models = {
        'LightGBM': LGBMRegressor(random_state=SEED, verbosity=-1, **gpu_params.get('lightgbm', {})),
        'XGBoost': XGBRegressor(random_state=SEED, verbosity=0, **gpu_params.get('xgboost', {})),
        'CatBoost': CatBoostRegressor(random_state=SEED, verbose=0, **gpu_params.get('catboost', {})),
        'RandomForest': RandomForestRegressor(n_estimators=100, random_state=SEED, n_jobs=-1),
        'GradientBoosting': GradientBoostingRegressor(n_estimators=100, random_state=SEED),
        'SVR': SVR(),
    }

    for name, model in tqdm(tree_models.items(), desc="比較樹模型"):
        pipeline = Pipeline(steps=[
            ('preprocessor', preprocessor),
            ('regressor', model)
        ])
        try:
            pipeline.fit(X_train, y_train)
            y_pred = pipeline.predict(X_test)
            results[name] = evaluate_regression(y_test, y_pred, label=name)
        except Exception as e:
            logging.error(f"{name} 訓練失敗：{e}")

    # --- Stacking ---
    try:
        logging.info("訓練 Stacking 模型...")
        stacking = build_stacking_regressor(gpu_params)
        stacking_pipeline = Pipeline(steps=[
            ('preprocessor', preprocessor),
            ('regressor', stacking)
        ])
        stacking_pipeline.fit(X_train, y_train)
        y_pred_stack = stacking_pipeline.predict(X_test)
        results['StackingRegressor'] = evaluate_regression(y_test, y_pred_stack, label='StackingRegressor')
    except Exception as e:
        logging.error(f"Stacking 訓練失敗：{e}")

    # --- Attention-LSTM ---
    try:
        logging.info("訓練 Attention-LSTM 模型...")
        X_train_transformed = preprocessor.fit_transform(X_train)
        X_test_transformed = preprocessor.transform(X_test)
        input_dim = X_train_transformed.shape[1]

        lstm_result = train_attention_lstm(
            X_train_transformed, y_train.values,
            X_test_transformed, y_test.values,
            input_dim
        )
        if lstm_result is not None:
            results['Attention-LSTM'] = {
                k: v for k, v in lstm_result.items() if k not in ['model', 'y_pred']
            }
    except Exception as e:
        logging.error(f"Attention-LSTM 訓練失敗：{e}")

    return results


# ============================================================
# 單日迴歸模型訓練
# ============================================================

def train_day_regression(day, merged_data, preprocessor, gpu_params, output_dir='output'):
    """
    ★ 訓練某一天的迴歸模型：
    1. Lasso + RF 二次特徵篩選
    2. 比較所有模型（含 Stacking + Attention-LSTM）
    3. Optuna 調 LightGBM 超參數
    4. 最終用最佳 LightGBM 作為主模型
    """
    logging.info(f"\n===== 訓練 Day {day} 迴歸模型 =====")
    target_col = f'Future_Price_Change_Day{day}'

    excluded = [f'Future_Price_Change_Day{i}' for i in PREDICTION_DAYS] + ['Closing_Price', 'Day']
    feature_cols = [c for c in merged_data.columns if c not in excluded]
    X = merged_data[feature_cols]
    y = merged_data[target_col]

    if len(X) < 100:
        logging.warning(f"Day {day} 樣本不足 ({len(X)})，跳過。")
        return None

    X_train, X_test, y_train, y_test = train_test_split(X, y, train_size=TRAIN_RATIO, random_state=SEED)

    # ★ 模型端 Lasso + RF 特徵選擇
    selected_features = select_features_at_model_stage(X_train, y_train)
    X_train_sel = X_train[selected_features]
    X_test_sel = X_test[selected_features]
    logging.info(f"Day {day} 篩選後特徵數：{X_train_sel.shape[1]}")

    # 更新 preprocessor 的數值/類別欄位
    num_cols = X_train_sel.select_dtypes(include=[np.number]).columns.tolist()
    cat_cols = X_train_sel.select_dtypes(include=['category', 'object']).columns.tolist()

    numeric_transformer = Pipeline(steps=[
        ('scaler', StandardScaler()),
        ('power_transform', PowerTransformer(method='yeo-johnson'))
    ])
    categorical_transformer = OneHotEncoder(handle_unknown='ignore', sparse_output=False)

    local_preprocessor = ColumnTransformer(
        transformers=[
            ('num', numeric_transformer, num_cols),
            ('cat', categorical_transformer, cat_cols)
        ],
        remainder='drop'
    )

    # ★ 比較所有模型（含 Stacking + Attention-LSTM）
    compare_results = compare_all_regression_models(
        X_train_sel, y_train, X_test_sel, y_test,
        local_preprocessor, gpu_params
    )
    logging.info(f"Day {day} 模型比較結果：")
    for name, metrics in compare_results.items():
        logging.info(f"  {name}: R²={metrics.get('R2', 'N/A')}")

    # ★ Optuna 調 LightGBM 超參數
    try:
        study = optuna.create_study(direction='minimize')
        obj = create_optuna_objective_regression(X_train_sel, y_train, local_preprocessor, gpu_params)
        study.optimize(obj, n_trials=N_OPTUNA_TRIALS, show_progress_bar=True)
        logging.info(f"Day {day} Optuna 最佳參數：{study.best_params}")
        logging.info(f"Day {day} 最佳 MSE：{study.best_value:.4f}")
    except Exception as e:
        logging.error(f"Day {day} Optuna 失敗：{e}")
        return None

    # 用最佳參數訓練
    best_params = {k: v for k, v in study.best_params.items()}
    best_params.update({'random_state': SEED, 'verbosity': -1})
    best_params.update(gpu_params.get('lightgbm', {}))

    best_lgbm = LGBMRegressor(**best_params)
    best_pipeline = Pipeline(steps=[
        ('preprocessor', local_preprocessor),
        ('regressor', best_lgbm)
    ])

    try:
        best_pipeline.fit(X_train_sel, y_train)
        y_pred = best_pipeline.predict(X_test_sel)
    except Exception as e:
        logging.error(f"Day {day} 最佳模型訓練失敗：{e}")
        return None

    evaluate_regression(y_test, y_pred, label=f"Day {day} Optuna 最佳 LightGBM")

    # 繪圖
    os.makedirs(output_dir, exist_ok=True)
    plot_prediction_scatter(y_test, y_pred,
        f'Day {day} 最佳迴歸模型預測結果',
        os.path.join(output_dir, f'Prediction_Day{day}.png'))

    # 特徵重要性
    try:
        feat_names = local_preprocessor.get_feature_names_out()
    except Exception:
        feat_names = [f'F{i}' for i in range(len(best_lgbm.feature_importances_))]

    if hasattr(best_lgbm, 'feature_importances_'):
        plot_feature_importance(
            best_lgbm.feature_importances_, list(feat_names),
            f'Day {day} 特徵重要性 (Top 20)',
            os.path.join(output_dir, f'FeatureImportance_Day{day}.png')
        )

    # SHAP
    try:
        X_test_tr = local_preprocessor.transform(X_test_sel)
        interpret_with_shap(best_lgbm, X_test_tr, list(feat_names),
                            os.path.join(output_dir, f'SHAP_Day{day}.png'))
    except Exception as e:
        logging.warning(f"Day {day} SHAP 失敗：{e}")

    # 儲存
    model_path = os.path.join(output_dir, f'best_regression_model_day{day}.pkl')
    joblib.dump(best_pipeline, model_path)
    logging.info(f"Day {day} 模型已儲存：{model_path}")

    return best_pipeline


# ============================================================
# 單日分類模型訓練
# ============================================================

def train_day_classification(day, merged_data, preprocessor, gpu_params, output_dir='output'):
    """訓練某一天的分類模型。"""
    logging.info(f"\n===== 訓練 Day {day} 分類模型 =====")
    target_col = f'Price_Label_Day{day}'

    excluded = (
        [f'Price_Label_Day{i}' for i in PREDICTION_DAYS]
        + [f'Future_Price_Change_Day{i}' for i in PREDICTION_DAYS]
        + ['Closing_Price', 'Day']
    )
    feature_cols = [c for c in merged_data.columns if c not in excluded]
    X = merged_data[feature_cols]
    y = merged_data[target_col]

    if len(X) < 100:
        logging.warning(f"Day {day} 樣本不足，跳過。")
        return None

    X_train, X_temp, y_train, y_temp = train_test_split(
        X, y, train_size=TRAIN_RATIO, random_state=SEED, stratify=y
    )
    X_val, X_test, y_val, y_test = train_test_split(
        X_temp, y_temp, test_size=0.5, random_state=SEED, stratify=y_temp
    )

    # Optuna
    try:
        study = optuna.create_study(direction='minimize')
        obj = create_optuna_objective_classification(X_train, y_train, preprocessor, gpu_params)
        study.optimize(obj, n_trials=N_OPTUNA_TRIALS, show_progress_bar=True, catch=(Exception,))
        logging.info(f"Day {day} Optuna 最佳參數：{study.best_params}")
    except Exception as e:
        logging.error(f"Day {day} Optuna 失敗：{e}")
        return None

    bp = study.best_params
    model_type = bp.get('model_type', 'LightGBM')

    if model_type == 'LightGBM':
        best_model = LGBMClassifier(
            objective='multiclass', num_class=3, verbosity=-1,
            n_estimators=bp.get('lgbm_n_est', 100), num_leaves=bp.get('lgbm_leaves', 31),
            learning_rate=bp.get('lgbm_lr', 0.05), colsample_bytree=bp.get('lgbm_col', 0.8),
            subsample=bp.get('lgbm_sub', 0.8), min_child_samples=bp.get('lgbm_child', 20),
            random_state=SEED, **gpu_params.get('lightgbm', {})
        )
    elif model_type == 'XGBoost':
        best_model = XGBClassifier(
            objective='multi:softprob', num_class=3,
            max_depth=bp.get('xgb_depth', 6), learning_rate=bp.get('xgb_lr', 0.05),
            n_estimators=bp.get('xgb_n_est', 100), subsample=bp.get('xgb_sub', 0.8),
            colsample_bytree=bp.get('xgb_col', 0.8), eval_metric='mlogloss',
            random_state=SEED, verbosity=0, **gpu_params.get('xgboost', {})
        )
    else:
        best_model = CatBoostClassifier(
            loss_function='MultiClass', classes_count=3,
            iterations=bp.get('cat_iter', 100), depth=bp.get('cat_depth', 6),
            learning_rate=bp.get('cat_lr', 0.05), l2_leaf_reg=bp.get('cat_l2', 3.0),
            random_state=SEED, verbose=0, **gpu_params.get('catboost', {})
        )

    try:
        best_model.fit(X_train, y_train)
        y_pred_test = best_model.predict(X_test)
    except Exception as e:
        logging.error(f"Day {day} 分類模型訓練失敗：{e}")
        return None

    test_metrics = evaluate_classification(y_test, y_pred_test, label=f"Day {day} 測試集")

    os.makedirs(output_dir, exist_ok=True)
    plot_confusion_mat(
        test_metrics['ConfusionMatrix'],
        f'Day {day} {model_type} 混淆矩陣',
        os.path.join(output_dir, f'ConfusionMatrix_Day{day}.png')
    )

    if hasattr(best_model, 'feature_importances_'):
        plot_feature_importance(
            best_model.feature_importances_, X_train.columns.tolist(),
            f'Day {day} {model_type} 特徵重要性',
            os.path.join(output_dir, f'FeatureImportance_Day{day}.png')
        )

    model_path = os.path.join(output_dir, f'best_classification_model_day{day}.pkl')
    joblib.dump(best_model, model_path)
    logging.info(f"Day {day} 分類模型已儲存：{model_path}（{model_type}）")

    return best_model


# ============================================================
# 主函式
# ============================================================

def main():
    start_time = time.time()
    output_dir = 'output'
    os.makedirs(output_dir, exist_ok=True)

    # 1. 讀取資料
    try:
        df = pd.read_csv(INPUT_FILE)
        logging.info(f"資料讀取完成，大小：{df.shape}")
    except Exception as e:
        logging.error(f"讀取資料失敗：{e}")
        return

    # 2. 清理
    df.replace([np.inf, -np.inf], np.nan, inplace=True)
    df_cleaned = df.dropna().dropna(axis=1, how='all')
    check_data_quality(df_cleaned, "清理後")

    # 3. Company_Code 處理
    company_col = None
    for c in ['Company_Code', 'Company Code']:
        if c in df_cleaned.columns:
            company_col = c
            break
    if company_col:
        df_cleaned[company_col] = df_cleaned[company_col].astype(str).astype('category')

    # 4. GPU 偵測
    gpu_params = detect_gpu_availability()

    # 5. 特徵 / 目標分離
    target_base = 'Future_Price_Change'
    closing_col = next((c for c in ['Closing_Price', 'Closing Price'] if c in df_cleaned.columns), None)

    excluded_base = [target_base]
    if closing_col:
        excluded_base.append(closing_col)

    X = df_cleaned.drop(columns=[c for c in excluded_base if c in df_cleaned.columns], errors='ignore')
    y = df_cleaned[target_base]

    # 6. 預處理器
    numeric_cols = [c for c in X.select_dtypes(include=[np.number]).columns
                    if c not in ['Day', 'Year', 'Month', 'Day_Date']]
    categorical_cols = X.select_dtypes(include=['category', 'object']).columns.tolist()

    numeric_transformer = Pipeline(steps=[
        ('scaler', StandardScaler()),
        ('power_transform', PowerTransformer(method='yeo-johnson'))
    ])
    categorical_transformer = OneHotEncoder(handle_unknown='ignore', sparse_output=False)

    preprocessor = ColumnTransformer(
        transformers=[
            ('num', numeric_transformer, numeric_cols),
            ('cat', categorical_transformer, categorical_cols)
        ],
        remainder='drop'
    )

    # 7. 建立多日目標
    for day in PREDICTION_DAYS:
        if TASK_MODE == 'regression':
            X[f'Future_Price_Change_Day{day}'] = y.shift(-day)
        else:
            if company_col and closing_col:
                fp = df_cleaned.groupby(company_col)[closing_col].shift(-day)
                change = fp - df_cleaned[closing_col]
                X[f'Price_Label_Day{day}'] = change.apply(price_to_label)
            else:
                X[f'Price_Label_Day{day}'] = y.shift(-day).apply(price_to_label)

    required = [
        f'Future_Price_Change_Day{d}' if TASK_MODE == 'regression' else f'Price_Label_Day{d}'
        for d in PREDICTION_DAYS
    ]
    merged_data = X.dropna(subset=required).copy()
    logging.info(f"合併後資料大小：{merged_data.shape}")

    # 8. 訓練
    models = {}
    for day in PREDICTION_DAYS:
        if TASK_MODE == 'regression':
            model = train_day_regression(day, merged_data, preprocessor, gpu_params, output_dir)
        else:
            model = train_day_classification(day, merged_data, preprocessor, gpu_params, output_dir)
        if model is not None:
            models[day] = model

    # 9. 總覽
    logging.info("\n===== 模型訓練結果總覽 =====")
    for day in models:
        logging.info(f"Day {day}：模型已儲存 ✓")
    logging.info(f"共成功訓練 {len(models)}/{len(list(PREDICTION_DAYS))} 個模型。")

    elapsed = time.time() - start_time
    logging.info(f"程式總執行時間：{elapsed:.2f} 秒")
    print(f"\n程式執行完成。詳情請查看 '{LOG_FILE}'。")


if __name__ == "__main__":
    main()
