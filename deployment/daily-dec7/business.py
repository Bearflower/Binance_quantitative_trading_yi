"""发布后只读核验真实报价，不能修改交易或历史验收证据。"""
import math
import posixpath


def require(value, message):
    if not value:
        raise RuntimeError(message)


def verify_quotes(symbols, rows, registry, required, *, now, max_age, minimum):
    require(bool(symbols) and len(set(symbols)) == len(symbols), '请求分母不完整')
    require(set(rows) == set(symbols) and set(required) <= set(symbols), '报价清单不完整')
    require(0 < minimum <= 1 and max_age > 0 and math.isfinite(now), '时效或覆盖契约非法')
    fresh = {}
    for symbol in symbols:
        row, asset = rows[symbol], registry.get(symbol, {})
        try:
            provider = row.get('provider')
            wanted = asset.get('cg_id') if provider == 'coingecko' else asset.get('cmc_id') if provider == 'coinmarketcap' else None
            value, observed, available = (float(row[k]) for k in ('value', 'as_of', 'available_at'))
            if (row.get('source') in ('cache_hit', 'coingecko', 'coinmarketcap', 'coingecko_cache')
                and row.get('is_proxy') is False and row.get('missing_reason') is None
                and wanted is not None and str(row.get('provider_asset_id')) == str(wanted)
                and not (provider == 'coinmarketcap' and asset.get('cmc_enabled') is False)
                and math.isfinite(value) and value > 0
                and 0 <= now-observed <= max_age and observed <= available <= now):
                fresh[symbol] = row
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    require(set(required) <= set(fresh), '新增身份没有真实有效报价')
    require(len(fresh)/len(symbols) >= minimum, '完整分母的真实市值覆盖不足')
    return dict(requested_count=len(symbols), fresh_count=len(fresh),
                fresh_coverage=len(fresh)/len(symbols), missing_symbols=sorted(set(symbols)-set(fresh)),
                required_quotes={symbol:fresh[symbol] for symbol in required})


def verify_mounts(body, spec):
    host = body['HostConfig']
    targets = [bind.split(':')[1] for bind in host.get('Binds') or []]
    targets += [mount.get('Target', '') for mount in host.get('Mounts') or []]
    for target in targets:
        if not target:
            continue
        target = posixpath.normpath(target)
        require(not any('/app/'+path == target or ('/app/'+path).startswith(target.rstrip('/')+'/')
                        for path in spec['files']), '运行文件会被挂载覆盖')
