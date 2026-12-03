"""Extract the exact team 19-column SQL panel; independently verify every source value."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import time
import numpy as np
import pandas as pd
from src.etl.common import ROOT, adapted_sql, connect, connection_args

COLUMNS = [
    'date', 'store_nbr', 'family', 'sales', 'onpromotion', 'city', 'state', 'store_type', 'cluster',
    'is_holiday_national', 'is_holiday_regional', 'is_holiday_local', 'is_workday', 'is_event',
    'holiday_type', 'transactions', 'dcoilwtico', 'is_available', 'series_launched',
]
FLAGS = ['is_holiday_national', 'is_holiday_regional', 'is_holiday_local', 'is_workday',
         'is_event', 'is_available', 'series_launched']

def normalize(df):
    df = df[COLUMNS].copy()
    df['date'] = pd.to_datetime(df['date']).astype('datetime64[ns]')
    for c in ('sales', 'dcoilwtico', 'transactions'):
        df[c] = pd.to_numeric(df[c], errors='raise').astype('float64')
    for c in ('store_nbr', 'onpromotion', 'cluster'):
        df[c] = df[c].astype('int64')
    for c in FLAGS:
        df[c] = df[c].astype('int8')
    return df.sort_values(['store_nbr', 'family', 'date']).reset_index(drop=True)

def independent_reference(raw_dir):
    """Separate raw joins and holiday resolution, not a projection of the SQL result."""
    train = pd.read_csv(raw_dir / 'train.csv', parse_dates=['date'])
    train = train.loc[train.date.ge('2015-06-01')].copy()
    test = pd.read_csv(raw_dir / 'test.csv', parse_dates=['date']).assign(sales=np.nan)
    base = pd.concat([train, test], ignore_index=True)
    stores = pd.read_csv(raw_dir / 'stores.csv')
    base = base.merge(stores.rename(columns={'type':'store_type'}), on='store_nbr', validate='many_to_one')
    for file, keys in [('oil',['date']), ('transactions',['date','store_nbr'])]:
        base = base.merge(pd.read_csv(raw_dir / f'{file}.csv', parse_dates=['date']), on=keys,
                          how='left', validate='many_to_one')
    totals = base.set_index(['date','store_nbr']).index.map(train.groupby(['date','store_nbr']).sales.sum())
    base['is_available'] = (base.sales.isna() | (totals > 0)).astype(int)
    first = train.loc[train.sales.gt(0)].groupby(['store_nbr','family']).date.min()
    launches = base.set_index(['store_nbr','family']).index.map(first)
    base['series_launched'] = (base.date.to_numpy() >= launches.to_numpy()).astype(int)
    scoped = []
    rank = {'Holiday':0, 'Transfer':1, 'Bridge':2, 'Additional':3}
    for row in pd.read_csv(raw_dir / 'holidays_events.csv', parse_dates=['date']).itertuples(index=False):
        hit = stores if row.locale == 'National' else stores.loc[
            stores['state' if row.locale == 'Regional' else 'city'].eq(row.locale_name)]
        off = (row.type == 'Holiday' and str(row.transferred).lower() != 'true') or row.type in ('Transfer','Bridge','Additional')
        for store in hit.store_nbr:
            scoped.append({'date':row.date, 'store_nbr':store,
                'is_holiday_national':int(off and row.locale == 'National'),
                'is_holiday_regional':int(off and row.locale == 'Regional'),
                'is_holiday_local':int(off and row.locale == 'Local'),
                'is_event':int(row.type == 'Event' and row.locale == 'National'),
                'is_workday':int(row.type == 'Work Day' and row.locale == 'National'),
                'off_rank':rank[row.type] if off else 99})
    flags = pd.DataFrame(scoped).groupby(['date','store_nbr'],as_index=False).agg(
        {**{c:'max' for c in FLAGS if c not in ('is_available','series_launched')}, 'off_rank':'min'})
    flags['holiday_type'] = flags.off_rank.map({v:k for k,v in rank.items()}).fillna('None')
    flags.loc[flags.is_workday.eq(1), 'holiday_type'] = 'Work Day'
    base = base.merge(flags.drop(columns='off_rank'), on=['date','store_nbr'], how='left', validate='many_to_one')
    for c in FLAGS:
        base[c] = base[c].fillna(0)
    base['holiday_type'] = base.holiday_type.fillna('None')
    return normalize(base)

def main():
    ap = argparse.ArgumentParser(description=__doc__); connection_args(ap)
    ap.add_argument('--raw-dir', type=Path, default=ROOT/'data/raw')
    ap.add_argument('--out', type=Path, default=ROOT/'data/interim/modelling.parquet')
    a = ap.parse_args()
    sql = adapted_sql(ROOT/'sql/03_extract_modelling.sql',a.database)
    conn = connect(a); cur = conn.cursor()
    cur.execute('EXPLAIN ' + sql.strip().rstrip(';'))
    plan = [dict(zip([c[0] for c in cur.description],r)) for r in cur.fetchall()]
    start = time.perf_counter(); cur.execute(sql)
    columns = [c[0] for c in cur.description]; rows = []
    assert columns == COLUMNS, {'unexpected_sql_columns':columns}
    while True:
        batch = cur.fetchmany(100_000)
        if not batch: break
        rows.extend(batch)
    elapsed = time.perf_counter()-start; conn.close()
    result = normalize(pd.DataFrame.from_records(rows,columns=columns)); del rows
    lab = result.sales.notna()
    counts = {'rows':len(result),'columns':len(columns),'labelled':int(lab.sum()),'test':int((~lab).sum()),
        'dates':int(result.date.nunique()),'series':len(result[['store_nbr','family']].drop_duplicates()),
        'duplicates':int(result.duplicated(['date','store_nbr','family']).sum()),
        'unavailable_labelled':int((lab & result.is_available.eq(0)).sum()),
        'unlaunched_labelled':int((lab & result.series_launched.eq(0)).sum()),
        'test_labels_null':bool(result.loc[~lab,'sales'].isna().all()),
        'test_available':bool(result.loc[~lab,'is_available'].eq(1).all()),
        'sales_sum':round(float(result.loc[lab,'sales'].sum()),2)}
    expected = dict(rows=1463022,columns=19,labelled=1434510,test=28512,dates=821,series=1782,
        duplicates=0,unavailable_labelled=40854,unlaunched_labelled=107903,
        test_labels_null=True,test_available=True,sales_sum=646828330.14)
    assert counts == expected, {'actual':counts,'expected':expected}
    reference = independent_reference(a.raw_dir); parity = {}
    for col in columns:
        x,y = result[col],reference[col]
        if pd.api.types.is_numeric_dtype(x):
            ok = np.isclose(x.to_numpy(dtype=float),y.to_numpy(dtype=float),rtol=1e-12,atol=1e-8,equal_nan=True)
        else: ok = x.eq(y) | (x.isna() & y.isna())
        parity[col] = int((~ok).sum())
    assert not any(parity.values()), {'source_parity_mismatches':parity}
    pd.testing.assert_frame_equal(result, reference, check_exact=False, rtol=1e-12, atol=1e-8)
    a.out.parent.mkdir(parents=True,exist_ok=True)
    temp = a.out.with_suffix('.tmp.parquet'); result.to_parquet(temp,index=False); temp.replace(a.out)
    result.to_csv(a.out.with_suffix('.csv.gz'),index=False)
    test = pd.read_csv(a.raw_dir/'test.csv',parse_dates=['date'])
    test[['id','date','store_nbr','family']].to_csv(a.out.parent/'submission_mapping.csv',index=False)
    report = {'database':a.database,'sql_extract_seconds':elapsed,'checks':counts,
        'all_checks_passed':True,'all_19_columns_raw_reference_match':True,'mismatch_counts':parity,
        'dtypes':{c:str(result[c].dtype) for c in columns},'explain':plan,
        'team_contract_check':'Run scripts/verify_team_integration.py for the real team checker'}
    (ROOT/'reports/validation/extract_validation.json').write_text(json.dumps(report,default=str,indent=2)+'\n')
    print(json.dumps(counts,indent=2)); print('Independent raw parity: 19/19 columns PASS')

if __name__ == '__main__': main()
