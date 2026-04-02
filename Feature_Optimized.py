"""
特徵工程模組（融合優化版 v2）
重點保留：
  ● Lasso 特徵篩選 + RandomForest 雙重篩選
  ● PowerTransformer 優化數據分佈
  ● 滯後 / 滾動 / 差分 / 交互 / 多項式特徵
  ● 高相關性移除 + 低方差移除
"""

import pandas as pd
import numpy as np
import logging
import sys
import re
import time
from itertools import combinations
from tqdm import tqdm

from sklearn.preprocessing import StandardScaler, PowerTransformer, PolynomialFeatures
from sklearn.feature_selection import VarianceThreshold
from sklearn.linear_model import Lasso
from sklearn.ensemble import RandomForestRegressor
from sklearn.model_selection import TimeSeriesSplit

import matplotlib.pyplot as plt

plt.rcParams['font.sans-serif'] = ['Microsoft JhengHei']
plt.rcParams['axes.unicode_minus'] = False

# ============================================================
# 日誌配置
# ============================================================
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('feature_engineering.log', encoding='utf-8'),
        logging.StreamHandler(sys.stdout)
    ]
)


# ============================================================
# 工具函式
# ============================================================

def optimize_dtypes(df: pd.DataFrame) -> pd.DataFrame:
    """優化資料型態以節省記憶體。"""
    for col in df.select_dtypes(include=['float64']).columns:
        df[col] = pd.to_numeric(df[col], downcast='float')
    for col in df.select_dtypes(include=['int64']).columns:
        df[col] = pd.to_numeric(df[col], downcast='integer')
    for col in df.select_dtypes(include=['object']).columns:
        if df[col].nunique() / len(df) < 0.5:
            df[col] = df[col].astype('category')
    return df


def check_data_quality(df: pd.DataFrame, stage: str) -> None:
    """檢查並記錄資料品質。"""
    logging.info(f"===== {stage} =====")
    logging.info(f"資料集大小：{df.shape}")
    logging.info(f"NaN 值總數：{df.isna().sum().sum()}")
    logging.info(f"INF 值總數：{df.isin([np.inf, -np.inf]).sum().sum()}")


def clean_column_names(df: pd.DataFrame) -> pd.DataFrame:
    """清理欄位名稱，移除特殊字元。"""
    df.columns = (
        df.columns
        .str.replace(r'[^\w]', '_', regex=True)
        .str.replace(r'\s+', '_', regex=True)
        .str.strip('_')
    )
    df = df.loc[:, ~df.columns.duplicated()]
    logging.info("已清理欄位名稱並移除重複欄位。")
    return df


# ============================================================
# 缺失值填補
# ============================================================

def impute_missing_values(df: pd.DataFrame, group_col: str) -> pd.DataFrame:
    """
    用組內平均數填補數值型缺失值，
    用組內眾數填補類別型缺失值，
    再用線性插值法補齊。
    """
    numeric_cols = df.select_dtypes(include=[np.number]).columns.tolist()
    categorical_cols = df.select_dtypes(include=['object', 'category']).columns.tolist()

    for exclude in ['Future_Price_Change', 'Closing_Price']:
        if exclude in numeric_cols:
            numeric_cols.remove(exclude)
        if exclude in categorical_cols:
            categorical_cols.remove(exclude)

    if numeric_cols:
        df.loc[:, numeric_cols] = df.groupby(group_col)[numeric_cols].transform(
            lambda x: x.fillna(x.mean())
        )

    for col in categorical_cols:
        df[col] = df.groupby(group_col)[col].transform(
            lambda x: x.fillna(x.mode().iloc[0] if not x.mode().empty else x)
        )

    if numeric_cols:
        df.loc[:, numeric_cols] = df.groupby(group_col, group_keys=False)[numeric_cols].apply(
            lambda group: group.interpolate(method='linear')
        )

    df.reset_index(drop=True, inplace=True)
    logging.info(f"已根據 '{group_col}' 分組完成缺失值填補與插值。")
    return df


# ============================================================
# PowerTransformer 預處理（優化數據分佈）
# ============================================================

def apply_power_transform(df: pd.DataFrame, exclude_cols: list = None) -> pd.DataFrame:
    """
    對數值型欄位套用 PowerTransformer (Yeo-Johnson)，
    讓資料更接近常態分佈，提升後續模型的效果。
    """
    if exclude_cols is None:
        exclude_cols = []

    numeric_cols = [
        c for c in df.select_dtypes(include=[np.number]).columns
        if c not in exclude_cols
    ]

    if not numeric_cols:
        logging.warning("沒有可進行 PowerTransform 的數值欄位。")
        return df

    pt = PowerTransformer(method='yeo-johnson', standardize=True)

    try:
        df_filled = df[numeric_cols].fillna(0)
        transformed = pt.fit_transform(df_filled)
        df[numeric_cols] = transformed
        logging.info(f"已對 {len(numeric_cols)} 個數值欄位套用 PowerTransformer (Yeo-Johnson)。")
    except Exception as e:
        logging.warning(f"PowerTransformer 套用失敗：{e}，改用 StandardScaler。")
        scaler = StandardScaler()
        df_filled = df[numeric_cols].fillna(0)
        df[numeric_cols] = scaler.fit_transform(df_filled)
        logging.info("已改用 StandardScaler 進行標準化。")

    return df


# ============================================================
# 特徵建立
# ============================================================

def create_lag_features(df, group_col, feature_cols, lags=None):
    """建立滯後特徵。"""
    if lags is None:
        lags = [1, 2, 3, 5, 7]
    for feat in feature_cols:
        for lag in lags:
            df[f'{feat}_lag_{lag}'] = df.groupby(group_col)[feat].shift(lag)
    logging.info(f"已建立滯後特徵，滯後天數：{lags}。")
    return df


def create_rolling_features(df, group_col, feature_cols, windows=None):
    """建立滾動統計特徵（平均、標準差）。"""
    if windows is None:
        windows = [3, 5, 7, 14, 21]
    for feat in feature_cols:
        for w in windows:
            df[f'{feat}_roll_mean_{w}'] = df.groupby(group_col)[feat].transform(
                lambda x: x.rolling(w, min_periods=1).mean()
            )
            df[f'{feat}_roll_std_{w}'] = df.groupby(group_col)[feat].transform(
                lambda x: x.rolling(w, min_periods=1).std()
            )
    logging.info(f"已建立滾動統計特徵，視窗大小：{windows}。")
    return df


def create_diff_features(df, group_col, feature_cols, periods=None):
    """建立差分特徵。"""
    if periods is None:
        periods = [1, 3, 5]
    for feat in feature_cols:
        for p in periods:
            df[f'{feat}_diff_{p}'] = df.groupby(group_col)[feat].diff(p)
    logging.info(f"已建立差分特徵，差分期數：{periods}。")
    return df


def create_interaction_features(df, group_col, top_features, n=2):
    """建立交互特徵（兩兩相乘）。"""
    if len(top_features) < n:
        logging.warning(f"特徵數量 ({len(top_features)}) 少於 {n}，跳過交互特徵。")
        return df

    interaction_data = []
    for company in tqdm(df[group_col].unique(), desc="建立交互特徵"):
        company_df = df[df[group_col] == company].copy()
        for combo in combinations(top_features, n):
            col_name = f'{combo[0]}_{combo[1]}_interact'
            company_df[col_name] = company_df[combo[0]] * company_df[combo[1]]
        interaction_data.append(company_df)

    df = pd.concat(interaction_data).sort_index()
    num_combos = len(list(combinations(top_features, n)))
    logging.info(f"已建立交互特徵，組合數：{num_combos}。")
    return df


def create_polynomial_features(df, group_col, feature_cols, degree=2):
    """建立多項式特徵（按分組）。"""
    if len(feature_cols) < 2:
        logging.warning("特徵數量不足，跳過多項式特徵。")
        return df

    poly = PolynomialFeatures(degree=degree, interaction_only=True, include_bias=False)
    poly_list = []

    for company in tqdm(df[group_col].unique(), desc="建立多項式特徵"):
        company_df = df[df[group_col] == company].copy()
        X = company_df[feature_cols].fillna(0)
        try:
            X_poly = poly.fit_transform(X)
            poly_names = poly.get_feature_names_out(feature_cols)
            poly_df = pd.DataFrame(X_poly, columns=poly_names, index=company_df.index)
            poly_list.append(poly_df)
        except Exception as e:
            logging.warning(f"公司 {company} 多項式特徵建立失敗：{e}")
            continue

    if poly_list:
        poly_all = pd.concat(poly_list)
        new_cols = [c for c in poly_all.columns if c not in feature_cols]
        df = pd.concat([df, poly_all[new_cols]], axis=1)
        logging.info(f"已建立多項式特徵，新增 {len(new_cols)} 個欄位。")
    else:
        logging.warning("沒有建立任何多項式特徵。")
    return df


# ============================================================
# 特徵篩選（核心：Lasso + RandomForest 雙重篩選）
# ============================================================

def remove_highly_correlated_features(df, threshold=0.95):
    """移除高度相關的特徵。"""
    numeric_df = df.select_dtypes(include=[np.number])
    if numeric_df.shape[1] < 2:
        return df
    corr_matrix = numeric_df.corr().abs()
    upper = corr_matrix.where(np.triu(np.ones(corr_matrix.shape), k=1).astype(bool))
    to_drop = [col for col in upper.columns if any(upper[col] > threshold)]
    if to_drop:
        df = df.drop(columns=to_drop, errors='ignore')
        logging.info(f"已移除 {len(to_drop)} 個高相關特徵（threshold={threshold}）。")
    return df


def select_features_lasso_rf(
    df: pd.DataFrame,
    target_col: str,
    top_n: int = 30
) -> list:
    """
    ★ 核心特徵篩選：VarianceThreshold → Lasso → RandomForest 三階段。

    第一階段：VarianceThreshold 移除低方差特徵。
    第二階段：Lasso 回歸篩選非零係數特徵。
    第三階段：RandomForest + TimeSeriesSplit 計算特徵重要性。
    最終取 Lasso ∪ RF 的聯集，依重要性排序後取前 top_n。
    """
    logging.info("===== 開始 Lasso + RandomForest 特徵篩選 =====")

    numeric_cols = df.select_dtypes(include=[np.number]).columns.tolist()
    if target_col in numeric_cols:
        numeric_cols.remove(target_col)

    if not numeric_cols:
        logging.error("沒有數值型特徵可供篩選。")
        return []

    X = df[numeric_cols].copy()
    y = df[target_col].copy()

    # 處理 NaN
    valid_mask = X.notna().all(axis=1) & y.notna()
    X = X[valid_mask]
    y = y[valid_mask]
    logging.info(f"有效樣本數：{len(X)}")

    X_filled = X.fillna(0)
    y_filled = y.fillna(0)

    # ---- 第一階段：VarianceThreshold ----
    var_thresh = VarianceThreshold(threshold=0.1)
    try:
        X_var = var_thresh.fit_transform(X_filled)
        features_after_var = [
            f for f, keep in zip(numeric_cols, var_thresh.get_support()) if keep
        ]
        logging.info(f"[階段1] VarianceThreshold 後剩餘特徵數：{len(features_after_var)}")
    except Exception as e:
        logging.warning(f"VarianceThreshold 失敗：{e}，跳過。")
        X_var = X_filled.values
        features_after_var = numeric_cols.copy()

    # ---- 第二階段：Lasso ----
    features_lasso = []
    try:
        lasso = Lasso(alpha=0.01, random_state=42, max_iter=100000)
        lasso.fit(X_var, y_filled)
        features_lasso = [
            f for f, coef in zip(features_after_var, lasso.coef_) if coef != 0
        ]
        logging.info(f"[階段2] Lasso 篩選出特徵數：{len(features_lasso)}")
    except Exception as e:
        logging.warning(f"Lasso 篩選失敗：{e}。")

    # ---- 第三階段：RandomForest + TimeSeriesSplit ----
    features_rf = []
    importances = np.zeros(len(features_after_var))
    try:
        tscv = TimeSeriesSplit(n_splits=5)
        for train_idx, test_idx in tscv.split(X_var):
            rf = RandomForestRegressor(n_estimators=100, random_state=42, n_jobs=-1)
            rf.fit(X_var[train_idx], y_filled.iloc[train_idx])
            importances += rf.feature_importances_
        importances /= tscv.get_n_splits()
        features_rf = [
            f for f, imp in zip(features_after_var, importances) if imp > 0.001
        ]
        logging.info(f"[階段3] RandomForest 篩選出特徵數：{len(features_rf)}")
    except Exception as e:
        logging.warning(f"RandomForest 篩選失敗：{e}。")

    # ---- 合併 ----
    combined = list(set(features_lasso + features_rf))
    logging.info(f"Lasso ∪ RF 聯集特徵數：{len(combined)}")

    if len(combined) > top_n:
        importance_dict = dict(zip(features_after_var, importances))
        combined.sort(key=lambda f: importance_dict.get(f, 0), reverse=True)
        combined = combined[:top_n]

    # 保留類別型特徵
    cat_features = df.select_dtypes(include=['object', 'category']).columns.tolist()
    combined.extend([c for c in cat_features if c not in combined])

    logging.info(f"最終篩選特徵數（含類別型）：{len(combined)}")
    logging.info(f"前 10 個特徵：{combined[:10]}")
    return combined


# ============================================================
# 主函式
# ============================================================

def main():
    start_time = time.time()

    # ====== 可調整的參數 ======
    INPUT_FILE = 'Data.csv'
    OUTPUT_FILE = 'NewData1.csv'
    GROUP_COL = 'Company_Code'
    DATE_COL = 'Trading_Date'
    TARGET_COL = 'Future_Price_Change'
    TIME_SERIES_COLS = ['Closing_Price']
    TOP_N_FEATURES = 30

    # ------ 1. 讀取資料 ------
    try:
        df = pd.read_csv(INPUT_FILE, encoding='utf-8')
        logging.info(f"資料讀取完成，大小：{df.shape}")
    except FileNotFoundError:
        logging.error(f"找不到檔案 '{INPUT_FILE}'。")
        return
    except Exception as e:
        logging.error(f"讀取資料時發生錯誤：{e}")
        return

    # ------ 2. 基本清理 ------
    df = optimize_dtypes(df)
    df = clean_column_names(df)
    check_data_quality(df, "原始資料")
    df.replace([np.inf, -np.inf], np.nan, inplace=True)

    if GROUP_COL not in df.columns:
        logging.error(f"欄位 '{GROUP_COL}' 不存在。")
        return

    if DATE_COL in df.columns:
        df[DATE_COL] = pd.to_datetime(df[DATE_COL], errors='coerce')
        df[DATE_COL] = df[DATE_COL].ffill().bfill()
        df['Year'] = df[DATE_COL].dt.year
        df['Month'] = df[DATE_COL].dt.month
        df['Day_Date'] = df[DATE_COL].dt.day
        df.sort_values([GROUP_COL, DATE_COL], inplace=True)
        logging.info(f"已拆分 '{DATE_COL}' 並排序。")
    else:
        df.sort_values([GROUP_COL], inplace=True)

    df.reset_index(drop=True, inplace=True)

    # ------ 3. 缺失值填補 ------
    df = impute_missing_values(df, group_col=GROUP_COL)

    # ------ 4. 建立時間序列特徵 ------
    df = create_lag_features(df, GROUP_COL, TIME_SERIES_COLS, lags=[1, 2, 3, 5, 7])
    df = create_rolling_features(df, GROUP_COL, TIME_SERIES_COLS, windows=[3, 5, 7, 14, 21])
    df = create_diff_features(df, GROUP_COL, TIME_SERIES_COLS, periods=[1, 3, 5])

    # ------ 5. 建立交互與多項式特徵 ------
    exclude_for_poly = [TARGET_COL, DATE_COL, 'Year', 'Month', 'Day_Date']
    numeric_for_poly = [
        c for c in df.select_dtypes(include=[np.number]).columns
        if c not in exclude_for_poly
    ][:10]

    if len(numeric_for_poly) >= 2:
        top_for_interact = numeric_for_poly[:5]
        n_combos = len(list(combinations(top_for_interact, 2)))
        if n_combos <= 500:
            df = create_interaction_features(df, GROUP_COL, top_for_interact, n=2)
        top_for_poly = numeric_for_poly[:5]
        df = create_polynomial_features(df, GROUP_COL, top_for_poly, degree=2)

    df = df.fillna(0)

    # ------ 6. ★ PowerTransformer 優化數據分佈 ------
    df = apply_power_transform(
        df,
        exclude_cols=[TARGET_COL, GROUP_COL, DATE_COL, 'Year', 'Month', 'Day_Date']
    )

    # ------ 7. 移除冗餘特徵 ------
    df = remove_highly_correlated_features(df, threshold=0.95)

    # ------ 8. ★ Lasso + RF 特徵篩選 ------
    if TARGET_COL not in df.columns:
        logging.error(f"目標變數 '{TARGET_COL}' 不存在。")
        return

    selected_features = select_features_lasso_rf(df, target_col=TARGET_COL, top_n=TOP_N_FEATURES)

    if not selected_features:
        logging.error("特徵篩選後沒有可用的特徵。")
        return

    # ------ 9. 組合最終資料集 ------
    final_cols = list(dict.fromkeys(selected_features + [TARGET_COL]))
    df_final = df[[c for c in final_cols if c in df.columns]].copy()
    df_final = df_final.fillna(0)
    df_final = optimize_dtypes(df_final)

    logging.info(f"最終資料集大小：{df_final.shape}")
    check_data_quality(df_final, "最終資料")

    # ------ 10. 儲存 ------
    try:
        df_final.to_csv(OUTPUT_FILE, index=False, encoding='utf-8')
        logging.info(f"已儲存至 '{OUTPUT_FILE}'。")
    except Exception as e:
        logging.error(f"儲存時發生錯誤：{e}")
        return

    elapsed = time.time() - start_time
    logging.info(f"特徵工程總執行時間：{elapsed:.2f} 秒")
    print(f"特徵工程完成，已儲存至 '{OUTPUT_FILE}'。詳情請查看 'feature_engineering.log'。")


if __name__ == "__main__":
    main()
