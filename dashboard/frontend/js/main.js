/**
 * Dashboard 主逻辑
 * 页面交互和数据加载
 */

// ========================================
// Tooltip 全局浮层（渲染到 body 下，脱离父级 stacking context）
// 用 mouseenter/mouseleave（不冒泡、只触发一次）彻底避免 mouseover/out 级联闪烁
// ========================================
(function setupGlobalTooltip() {
    let tipEl = null;

    function getTipEl() {
        if (!tipEl && document.body) {
            tipEl = document.createElement('div');
            tipEl.className = 'global-tooltip';
            tipEl.style.pointerEvents = 'none'; // tooltip 绝不截获鼠标事件
            document.body.appendChild(tipEl);
        }
        return tipEl;
    }

    function positionTip(trigger) {
        const rect = trigger.getBoundingClientRect();
        const tip = getTipEl();
        // 用 opacity+visibility 做测量（让元素渲染布局但视觉不可见），不动 visible class
        tip.style.opacity = '0';
        tip.style.visibility = 'hidden';
        tip.style.top = '0';
        tip.style.left = '0';
        // 确保 tip 当前是"在 DOM 里渲染"状态——依赖 visible class 已由调用者加上
        if (!tip.classList.contains('visible')) tip.classList.add('visible');
        const w = tip.offsetWidth;
        const h = tip.offsetHeight;
        tip.style.opacity = '';
        tip.style.visibility = '';
        let top = rect.top - h - 8;
        let left = rect.left + rect.width / 2 - w / 2;
        if (top < 8) top = rect.bottom + 8;
        left = Math.max(8, Math.min(left, window.innerWidth - w - 8));
        tip.style.top = top + 'px';
        tip.style.left = left + 'px';
    }

    // 直接绑定（mouseenter/mouseleave 不冒泡，不能事件委托）
    function bindTooltip(trigger) {
        if (trigger.dataset.tipBound === '1') return;
        trigger.dataset.tipBound = '1';
        trigger.addEventListener('mouseenter', () => {
            const text = trigger.getAttribute('data-tip');
            if (!text) return;
            const tip = getTipEl();
            tip.textContent = text;
            tip.classList.add('visible');
            positionTip(trigger);
        });
        trigger.addEventListener('mouseleave', () => {
            const tip = getTipEl();
            if (tip) tip.classList.remove('visible');
        });
        // 触摸屏：touch 显示
        trigger.addEventListener('click', (e) => {
            e.stopPropagation();
            const text = trigger.getAttribute('data-tip');
            const tip = getTipEl();
            if (tip.classList.contains('visible')) {
                tip.classList.remove('visible');
            } else {
                tip.textContent = text || '';
                tip.classList.add('visible');
                positionTip(trigger);
            }
        });
    }

    // DOM 就绪后绑定所有 .tooltip
    function bindAll() {
        document.querySelectorAll('.tooltip[data-tip]').forEach(bindTooltip);
    }
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', bindAll);
    } else {
        bindAll();
    }

    // 动态新增的 .tooltip（MutationObserver）
    new MutationObserver((mutations) => {
        mutations.forEach(m => {
            m.addedNodes.forEach(n => {
                if (n.nodeType === 1) {
                    if (n.matches?.('.tooltip[data-tip]')) bindTooltip(n);
                    n.querySelectorAll?.('.tooltip[data-tip]').forEach(bindTooltip);
                }
            });
        });
    }).observe(document.documentElement, { childList: true, subtree: true });

    // 点击空白处关闭 tooltip（触摸屏）
    document.addEventListener('click', (e) => {
        if (!e.target.closest('.tooltip')) {
            const tip = getTipEl();
            if (tip) tip.classList.remove('visible');
        }
    });
})();

// 当前数据类型（daily/weekly/monthly/yearly）
let currentType = 'monthly';

// 图表实例
let trendChart = null;
let posUtilTrendChart = null;

/**
 * 初始化页面
 */
async function init() {
    console.log('Dashboard 初始化中...');

    // 设置事件监听
    setupEventListeners();

    // 加载数据
    await loadData();

    // 独立板块：AI 监控 / 风控（与 overview 并行加载，失败仅该卡回退 "--"）
    loadAiMonitor();
    loadRisk();
    loadGridSubaccount();
}

/**
 * 设置事件监听
 */
function setupEventListeners() {
    // 顶级导航：日/周/月切换（overview + 趋势图联动）
    document.querySelectorAll('.toggle-btn').forEach(btn => {
        btn.addEventListener('click', async () => {
            // 更新按钮状态
            document.querySelectorAll('.toggle-btn').forEach(b => {
                b.classList.remove('active');
                b.setAttribute('aria-checked', 'false');
            });

            btn.classList.add('active');
            btn.setAttribute('aria-checked', 'true');

            // 更新数据类型
            currentType = btn.dataset.range;

            // 重新加载数据
            await loadData();
        });
    });

    // 收益率周期切换已移除：收益率模块改为跟随顶部日/周/月/年切换（currentType）
    // 策略卡片点击
    document.querySelectorAll('.strategy-card').forEach(card => {
        card.addEventListener('click', (e) => {
            // 如果点击的是详情链接，让浏览器默认行为处理
            if (e.target.closest('.strategy-detail-link')) return;

            const strategy = card.dataset.strategy;
            window.location.href = `detail.html?strategy=${strategy}&type=${currentType}`;
        });

        card.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                const strategy = card.dataset.strategy;
                window.location.href = `detail.html?strategy=${strategy}&type=${currentType}`;
            }
        });
    });
}

/**
 * 加载数据
 */
let loadGeneration = 0;
async function loadData() {
    const generation = ++loadGeneration;
    const period = currentType;
    try {
        // 显示加载状态
        showLoading();
        await window.echartsReady;

        // 并行加载数据
        const [overview, trend] = await Promise.all([
            api.getOverview(period),
            api.getTrend(period, DashboardConfig.trend.defaultDays)
        ]);

        // 更新合约账户净资产（实时快照，不随日/周/月切换）
        await loadAccountEquity();

        // 更新收益率（跟随顶部日/周/月/年切换）
        if (generation !== loadGeneration) return;
        await loadReturns(period, generation);
        if (generation !== loadGeneration) return;

        // 更新总览
        updateOverview(overview);

        // 更新策略卡片
        updateStrategyCards(overview.strategies);

        // 更新趋势图
        if (trendChart) {
            trendChart.dispose();
        }
        trendChart = createTrendChart('trend-chart', trend);

        // 更新时间
        updateTimestamp();

        // 隐藏加载状态
        hideLoading();

    } catch (error) {
        if (generation !== loadGeneration) return;
        console.error('数据加载失败:', error);
        showError(error.message);
    }
}

/**
 * 加载并展示合约账户净资产
 * 实时快照（缓存由后端配置 cache_ttl_account 控制），不随日/周/月切换变化。
 */
async function loadAccountEquity() {
    const equityEl = document.querySelector('#account-equity');
    const timeEl = document.querySelector('#account-equity-time');
    const availEl = document.querySelector('#account-equity-avail');
    if (!equityEl) return;

    try {
        const data = await api.getAccountEquity();
        const value = parseFloat(data.total_equity);
        equityEl.textContent = value.toLocaleString('zh-CN', {
            minimumFractionDigits: 2,
            maximumFractionDigits: 2
        });
        equityEl.className = 'equity-value ' + (value >= 0 ? 'positive' : 'negative');
        if (timeEl) {
            timeEl.textContent = `截止 ${formatEquityTime(data.updated_at)}`;
        }
        if (availEl) {
            const avail = parseFloat(data.available_balance);
            availEl.textContent = `可用 ${avail.toLocaleString('zh-CN', {
                minimumFractionDigits: 2,
                maximumFractionDigits: 2
            })}`;
        }
    } catch (error) {
        console.warn('账户净资产加载失败:', error);
        equityEl.textContent = '--';
        equityEl.className = 'equity-value';
        if (timeEl) timeEl.textContent = '--';
        if (availEl) availEl.textContent = '可用 --';
    }
}

/**
 * 格式化净资产更新时间，如 "08/21 12:34"
 */
function formatEquityTime(isoStr) {
    const date = new Date(isoStr);
    if (isNaN(date.getTime())) return isoStr;
    const pad = (n) => String(n).padStart(2, '0');
    return `${pad(date.getMonth() + 1)}/${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

/**
 * 更新总览
 */
function metricReasonText(reason) {
    const reasons = {
        ledger_not_published: '收益报告未发布',
        income_coverage_incomplete: '交易所收入覆盖不足',
        strategy_attribution_incomplete: '策略归属未核全',
        no_completed_days: '所选期间无完整日',
        opening_capital_missing: '缺少期初资金快照',
        opening_capital_invalid: '期初资金基数无效',
        capital_source_unavailable: '资金快照暂不可用',
        sample_below_two_days: '日样本不足两天',
        zero_return_variance: '日收益无波动，夏普不可定义',
        verified_flat_baseline_missing: '缺少交易所空仓基线',
        fill_coverage_incomplete: '交易所成交覆盖不足',
        no_verified_closures: '暂无完整核实的平仓仓位',
        lifecycle_source_unavailable: '仓位核对数据暂不可用'
    };
    return reasons[reason] || '样本待核实';
}

function updateOverview(data) {
    const unrealizedValue = parseFloat(data.total_unrealized_pnl);
    const realizedValue = parseFloat(data.total_pnl);

    // 所选期间交易所净收益（含佣金和资金费）；浮动盈亏单列。
    const pnlValue = realizedValue;
    const totalPnl = document.querySelector('#total-pnl');
    let quality = document.getElementById('ledger-quality');
    if (!quality) {
        quality = document.createElement('div');
        quality.id = 'ledger-quality';
        quality.className = 'stat-label';
        totalPnl.parentElement.appendChild(quality);
    }
    const cutoverGap = data.cutover_income_gap;
    const classicIncome = data.verified_classic_income;
    quality.textContent = [
        cutoverGap ? '主汇总截至 PM 已核对水位' :
            data.account_coverage_complete ? '交易所 USDT 收入已核对' : '覆盖不完整，期间收益待核对',
        `未归属 ${data.unattributed_count ?? "—"} 笔 · 净额 ${formatNumber(data.unattributed_pnl, 8)} / 绝对额 ${formatNumber(data.unattributed_absolute, 8)} USDT`,
        data.income_archive_end_ms ? '含币安历史收入归档，部分归属已核对' : '',
        data.manual_attribution_count ? `含人工规则归属 ${data.manual_attribution_count} 条` : '',
        data.strategy_attribution_complete ? '' : '策略归属待核对',
        data.as_of ? `数据截至 ${formatEquityTime(data.as_of)}` : '',
        data.publication_status === 'stale' ? '刷新失败，显示上次核实报告' : '',
        data.stale_seconds > 0 ? `落后 ${Math.ceil(data.stale_seconds / 60)} 分钟` : '',
        Object.keys(data.other_asset_totals || {}).length ? '含非 USDT 收入，折算待核对' : '',
        cutoverGap ? `PM 尾段待核 ${formatEquityTime(new Date(cutoverGap.start_ms).toISOString())} 至 ${formatEquityTime(new Date(cutoverGap.end_ms).toISOString())}` : '',
        classicIncome ? `Classic 分段净收益 ${formatNumber(classicIncome.account_components.net_usdt, 8)} USDT，${classicIncome.income_count} 条流水，待归属 ${classicIncome.unattributed_count} 条，截至 ${formatEquityTime(classicIncome.as_of)}` :
            cutoverGap ? 'Classic 分段等待核对' : '',
        classicIncome?.publication_status === 'stale' ? 'Classic 分段显示上次核实结果' : ''
    ].filter(Boolean).join(' · ');
    totalPnl.textContent = formatNumber(pnlValue);
    totalPnl.className = 'stat-value ' + (pnlValue >= 0 ? 'positive' : 'negative');

    const winRate = document.querySelector('#win-rate');
    if (winRate) winRate.textContent = data.win_rate == null ? '待核算' : formatPercent(data.win_rate);
    const winRateSub = document.querySelector('#win-rate-sub');
    if (winRateSub) winRateSub.textContent = data.win_rate == null
        ? metricReasonText(data.win_rate_reason)
        : data.win_rate_reason === 'annual_verified_sample_only'
            ? `已核实样本 · 上半年 ${data.win_archive_sample_count} 笔 / 下半年 ${data.win_live_sample_count} 笔${data.manual_closure_count ? ` · 人工归属 ${data.manual_closure_count} 笔` : ''}`
            : `${data.total_closed} 笔已核实${data.win_rate_reason === 'archive_verified_sample_only' ? ' · 上半年样本' : data.win_sample_partial ? ' · 非期间全量' : ''}`;

    const realized = document.querySelector('#realized-pnl');
    if (realized) {
        realized.textContent = formatNumber(realizedValue);
        realized.className = 'stat-value ' + (realizedValue >= 0 ? 'positive' : 'negative');
    }

    const unrealized = document.querySelector('#total-unrealized-pnl');
    if (unrealized) {
        unrealized.textContent = formatNumber(unrealizedValue);
        unrealized.className = 'stat-value ' + (unrealizedValue >= 0 ? 'positive' : 'negative');
    }

    // 绩效序列尚未按交易所口径核对时，明确说明原因，不把旧口径数值混入。
    const period = data.total_verified_period;
    const gap = period ? `缺 ${period.missing_opening_days} 天期初权益` : metricReasonText(data.total_perf_reason);
    const windowLabel = period
        ? `已核实区间 ${formatPerfWindow(period.window_start, period.window_end, period.sample_count)}`
        : '';
    const sharpeEl = document.querySelector('#total-sharpe');
    if (sharpeEl) {
        const v = data.total_sharpe;
        sharpeEl.textContent = (v == null || Number.isNaN(Number(v))) ? '待核算' : Number(v).toFixed(2);
        sharpeEl.className = 'stat-value' + ((v != null && !Number.isNaN(v) && v > 0) ? ' positive' : '');
    }
    const sharpeSub = document.querySelector('#sharpe-sub');
    if (sharpeSub) sharpeSub.textContent = data.total_sharpe == null
        ? gap
        : formatPerfWindow(data.total_perf_window_start, data.total_perf_window_end,
                           data.total_perf_sample_count);
    // 最大回撤非 null 时显示负百分比。
    const ddEl = document.querySelector('#total-max-drawdown');
    if (ddEl) {
        const v = data.total_max_drawdown;
        ddEl.textContent = (v == null || Number.isNaN(Number(v))) ? '待核算'
            : `${Number(v) > 0 ? '-' : ''}${(Number(v) * 100).toFixed(1)}%`;
        ddEl.className = 'stat-value negative';
    }
    // 回撤/夏普的统计窗口（滚动回溯窗口，澄清"月度≠本自然月"）
    const ddSub = document.querySelector('#drawdown-sub');
    if (ddSub) {
        ddSub.textContent = data.total_max_drawdown == null
            ? gap
            : formatPerfWindow(data.total_perf_window_start, data.total_perf_window_end,
                               data.total_perf_sample_count);
    }
    const sharpePeriod = document.querySelector('#sharpe-verified-period');
    const drawdownPeriod = document.querySelector('#drawdown-verified-period');
    if (sharpePeriod) {
        sharpePeriod.hidden = !period;
        sharpePeriod.textContent = period
            ? `${windowLabel} · ${period.sharpe == null ? metricReasonText(period.reason) : `夏普 ${Number(period.sharpe).toFixed(2)}`}`
            : '';
    }
    if (drawdownPeriod) {
        drawdownPeriod.hidden = !period;
        drawdownPeriod.textContent = period
            ? `${windowLabel} · 回撤 ${(Number(period.max_drawdown) * 100).toFixed(2)}%`
            : '';
    }
}

/**
 * 格式化绩效样本窗口：如 "11个完整日 11/01~11/11"。
 * 无窗口数据时返回空串（调用方自行兜底）
 */
function formatPerfWindow(startIso, endIso, count, includeDates = true) {
    if (!startIso || !endIso) return '';
    const span = count ? `${count}个完整日` : '';
    if (!includeDates) return span;
    const mmdd = (s) => String(s).slice(5, 10).replace('-', '/');
    return `${span ? span + ' ' : ''}${mmdd(startIso)}~${mmdd(endIso)}`;
}

async function loadGridSubaccount() {
    const set = (id, value) => {
        const el = document.getElementById(id);
        if (el) el.textContent = value;
    };
    const clearSnapshot = () => {
        for (const id of ['grid-live-position', 'grid-live-orders', 'grid-live-fills',
                           'grid-live-last-trade', 'grid-live-unrealized',
                           'grid-live-phase', 'grid-live-cumulative']) set(id, '--');
        set('grid-live-time', '--');
        set('grid-live-note', '等待新的子账户快照');
    };
    try {
        const data = await api.getGridSubaccount();
        if (data.status !== 'ok') {
            const reasons = {snapshot_missing: '尚无子账户快照',
                snapshot_stale: '子账户快照已过期', snapshot_invalid: '子账户快照校验失败'};
            set('grid-live-state', reasons[data.reason] || '子账户数据暂不可用');
            clearSnapshot();
            return;
        }
        const state = data.engine_state === 'FLAT' ? '空仓待机'
            : data.engine_state === 'ACTIVE' ? '网格运行中' : data.engine_state;
        set('grid-live-state', `${state} · 风控 ${data.risk_status}`);
        const accountMode = data.account_scope === 'grid_subaccount_classic' ? '经典合约' : 'PM';
        set('grid-live-time', `${accountMode} 快照 ${formatEquityTime(new Date(data.as_of_ms).toISOString())}`);
        const qty = Number(data.net_qty);
        set('grid-live-position', qty === 0 ? '空仓' : `${qty > 0 ? '多' : '空'} ${Math.abs(qty)} ETH`);
        set('grid-live-orders', String(data.open_order_count));
        set('grid-live-fills', `${data.fill_count} 笔`);
        set('grid-live-last-trade', data.last_trade
            ? `${data.last_trade.side === 'BUY' ? '买' : '卖'} ${data.last_trade.quantity} @ ${data.last_trade.price}`
            : '尚无成交');
        const showPnl = (id, value) => {
            const el = document.getElementById(id);
            if (!el) return;
            el.textContent = `${formatNumber(value)} USDT`;
            el.className = Number(value) >= 0 ? 'positive' : 'negative';
        };
        showPnl('grid-live-phase', data.stage_pnl_usdt);
        showPnl('grid-live-cumulative', data.cumulative_pnl_usdt);
        showPnl('grid-live-unrealized', data.unrealized_pnl_usdt);
        set('grid-live-note', data.fill_count === 0
            ? '尚无自动网格成交。初始划转和上线前人工验收交易不计入网格成绩。'
            : '口径：执行器成交已实现盈亏－手续费＋ETHUSDT 资金费＋当前净仓未实现盈亏；不含初始划转和人工验收交易。');
    } catch (error) {
        clearSnapshot();
        set('grid-live-state', '子账户接口暂不可用');
    }
}

/**
 * 更新策略卡片
 */
function updateStrategyCards(strategies) {
    let extraOwners = document.getElementById('ledger-extra-owners');
    if (!extraOwners) {
        extraOwners = document.createElement('div');
        extraOwners.id = 'ledger-extra-owners';
        document.querySelector('.strategies-grid').insertAdjacentElement('afterend', extraOwners);
    }
    extraOwners.replaceChildren();
    strategies.forEach((strategy) => {
        if (strategy.id === 'grid' && Number(strategy.total_pnl ?? strategy.observed_pnl ?? 0) === 0) return;
        const card = Array.from(document.querySelectorAll('.strategy-card')).find(item => item.dataset.strategy === strategy.id);
        if (!card) {
            const row = document.createElement('p');
            const pnlText = strategy.total_pnl == null
                ? `已归属部分 ${strategy.observed_pnl == null ? '无样本' : formatNumber(strategy.observed_pnl)} USDT`
                : `已核实净收益 ${formatNumber(strategy.total_pnl)} USDT`;
            row.textContent = `${strategy.id === 'grid' ? '旧主账户网格记录' : strategy.name} · ${pnlText}`;
            extraOwners.appendChild(row);
            return;
        }

        const name = card.querySelector('.strategy-name');
        name.textContent = strategy.name;

        const pnl = card.querySelector('[data-metric="pnl"] .value');
        const partial = strategy.total_pnl == null;
        const shownPnl = partial ? strategy.observed_pnl : strategy.total_pnl;
        const pnlValue = shownPnl == null ? null : parseFloat(shownPnl);
        const label = card.querySelector('[data-metric="pnl"] .label');
        if (label) label.textContent = partial ? '已归属部分' : '已核实净收益';
        pnl.textContent = pnlValue == null || isNaN(pnlValue) ? '无样本' : formatNumber(pnlValue);
        pnl.className = 'value' + (pnlValue == null || isNaN(pnlValue) ? '' : ' ' + (pnlValue >= 0 ? 'positive' : 'negative'));
        pnl.title = partial ? '仅含已明确归属的交易所收入；未归属金额保留在账户总收益中' : '';

        const winRate = card.querySelector('[data-metric="win_rate"] .value');
        if (winRate) {
            winRate.textContent = strategy.win_rate == null ? '待核算' : formatPercent(strategy.win_rate);
            winRate.title = strategy.win_rate == null
                ? metricReasonText(strategy.win_rate_reason)
                : `${strategy.closed_count} 笔交易所仓位已完整核实；仅代表已核实样本`;
        }
        const winLabel = card.querySelector('[data-metric="win_rate"] .label');
        if (winLabel) winLabel.textContent = '已核实仓位胜率';

        const orderCount = card.querySelector('[data-metric="order_count"] .value');
        if (orderCount) {
            orderCount.textContent = strategy.order_count?.toLocaleString() ?? '待核对';
            orderCount.title = strategy.order_count == null
                ? metricReasonText(strategy.win_rate_reason)
                : '仅统计已核实完整平仓仓位关联的交易所委托；不是期间全部委托';
        }
        const orderLabel = card.querySelector('[data-metric="order_count"] .label');
        if (orderLabel) orderLabel.textContent = '已核实委托数';

        // 持仓量 / 持仓保证金（无上报时后端回 0，展示 0 / 0.00 保持布局稳定）
        const openCount = card.querySelector('[data-metric="open_position_count"] .value');
        if (openCount) openCount.textContent = (strategy.open_position_count ?? 0).toLocaleString();

        const openMargin = card.querySelector('[data-metric="open_margin"] .value');
        if (openMargin) {
            const margin = parseFloat(strategy.open_margin ?? 0);
            openMargin.textContent = (isNaN(margin) ? 0 : margin).toLocaleString('zh-CN', {
                minimumFractionDigits: 2,
                maximumFractionDigits: 2
            });
        }

        // 策略级已实现收益夏普
        const sharpeLabel = card.querySelector('[data-metric="sharpe"] .label');
        if (sharpeLabel) sharpeLabel.textContent = '已实现收益夏普';
        const strSharpe = card.querySelector('[data-metric="sharpe"] .value');
        if (strSharpe) {
            const v = strategy.sharpe;
            strSharpe.textContent = (v == null || Number.isNaN(Number(v))) ? '待核算' : Number(v).toFixed(2);
            strSharpe.title = v == null ? metricReasonText(strategy.perf_reason)
                : '交易所已实现净收入 / 期初资金快照；不含持仓浮盈亏';
            strSharpe.className = 'value' + ((v != null && !Number.isNaN(v) && v > 0) ? ' positive' : '');
        }
        // 策略级已实现收益回撤
        const ddLabel = card.querySelector('[data-metric="max_drawdown"] .label');
        if (ddLabel) ddLabel.textContent = '已实现收益回撤';
        const strDD = card.querySelector('[data-metric="max_drawdown"] .value');
        if (strDD) {
            const v = strategy.max_drawdown;
            strDD.textContent = (v == null || Number.isNaN(Number(v))) ? '待核算'
                : `${Number(v) > 0 ? '-' : ''}${(Number(v) * 100).toFixed(1)}%`;
            strDD.title = v == null ? metricReasonText(strategy.perf_reason)
                : '交易所已实现净收入回撤；不含持仓期浮亏';
            strDD.className = 'value negative';
        }
        // 策略级完整日样本窗口
        const strWin = card.querySelector('[data-metric="max_drawdown"] .metric-window');
        if (strWin) {
            strWin.textContent = strategy.max_drawdown == null
                ? metricReasonText(strategy.perf_reason)
                : formatPerfWindow(strategy.perf_window_start, strategy.perf_window_end,
                                   strategy.perf_sample_count, false);
        }
    });
}

/**
 * 加载并展示账户收益率（随周期联动：收益率 / 期初净资产 / 本期净盈亏）
 */
async function loadReturns(period, generation) {
    const yieldEl = document.querySelector('#returns-yield');
    const startEl = document.querySelector('#returns-start');
    const pnlEl = document.querySelector('#returns-pnl');
    const hintEl = document.querySelector('#returns-hint');
    const investmentEl = document.querySelector('#returns-investment');
    if (!yieldEl) return;

    yieldEl.classList.add('updating');

    try {
        const data = await api.getAccountReturns(period);
        if (generation !== loadGeneration) return;
        if (investmentEl) {
            investmentEl.textContent = data.investment_return_unavailable === false &&
                Number.isFinite(data.investment_return_yield)
                ? `现金流调整投资收益率：${formatSignedNumber(data.investment_return_yield)}`
                : '现金流调整投资收益率：待资金流水核对';
        }
        if (data.yield_unavailable) {
            // 历史快照积累中：收益率与期初/盈亏一律 "--"，并提示积累中
            yieldEl.textContent = '--';
            yieldEl.className = 'returns-value';
            if (startEl) startEl.textContent = '--';
            if (pnlEl) pnlEl.textContent = '--';
            if (hintEl) hintEl.textContent = '历史数据积累中';
        } else {
            yieldEl.textContent = data.yield_text || formatSignedNumber(data.yield);
            const pnlValue = parseFloat(data.period_pnl);
            yieldEl.className = 'returns-value ' + (pnlValue >= 0 ? 'positive' : 'negative');
            if (startEl) startEl.textContent = data.period_start_equity != null ? formatUsdt(data.period_start_equity) : '--';
            if (pnlEl) pnlEl.textContent = data.period_pnl != null ? formatUsdt(data.period_pnl) : '--';
            if (hintEl) hintEl.textContent = data.classic_start_date
                ? `仅统计经典账户，自 ${data.classic_start_date} 起`
                : (data.snapshot_date ? `快照日期 ${data.snapshot_date}` : '');
        }
    } catch (error) {
        if (generation !== loadGeneration) return;
        console.warn('收益率加载失败:', error);
        if (investmentEl) investmentEl.textContent = '现金流调整投资收益率：待资金流水核对';
        yieldEl.textContent = '--';
        yieldEl.className = 'returns-value';
        if (startEl) startEl.textContent = '--';
        if (pnlEl) pnlEl.textContent = '--';
        if (hintEl) hintEl.textContent = '';
    } finally {
        if (generation === loadGeneration) yieldEl.classList.remove('updating');
    }
}

/**
 * 加载 AI 监控数据（最近优化建议 + 月度资金分配 + 占用比趋势）
 */
async function loadAiMonitor() {
    const allocationEl = document.querySelector('#capital-allocation');
    const recEl = document.querySelector('#recommendations');
    if (!allocationEl && !recEl) return;

    try {
        const data = await api.getAiMonitor();
        renderCapitalAllocation(allocationEl, data.capital_allocation);
        renderSuggestions(recEl, data.recent_suggestions);
        await loadPositionUtilTrend();
    } catch (error) {
        console.warn('AI 监控加载失败:', error);
        if (allocationEl) allocationEl.textContent = '--';
        if (recEl) recEl.textContent = '--';
    }
}

/**
 * 加载并渲染 各策略占用比历史趋势（近30天按天聚合）
 */
async function loadPositionUtilTrend() {
    const trendEl = document.querySelector('#position-utilization-trend-chart');
    if (!trendEl) return;
    try {
        await window.echartsReady;
        // 占用比对账每小时更新一次，趋势取近30天
        const trendData = await api.getPositionUtilizationTrend(30);
        if (posUtilTrendChart) {
            posUtilTrendChart.dispose();
            posUtilTrendChart = null;
        }
        if (trendData && trendData.dates && trendData.dates.length) {
            posUtilTrendChart = createPositionUtilTrendChart('position-utilization-trend-chart', trendData);
        } else {
            trendEl.innerHTML = '<div class="ai-empty">暂无占用比趋势数据</div>';
        }
    } catch (error) {
        console.warn('占用比趋势加载失败:', error);
        trendEl.innerHTML = '<div class="ai-empty">占用比趋势加载失败</div>';
    }
}

/**
 * 渲染月度资金分配（本期 active 各策略分配金额 / 比例 / 收益率 / 排名）
 */
function renderCapitalAllocation(container, allocation) {
    if (!container) return;
    if (!allocation || !allocation.entries || allocation.entries.length === 0) {
        container.innerHTML = '<div class="ai-empty">暂无资金分配</div>';
        return;
    }
    const head = allocation.month
        ? `${allocation.month} 期 · 总资金 ${formatUsdt(allocation.total_capital)} USDT`
        : `总资金 ${formatUsdt(allocation.total_capital)} USDT`;
    const rows = allocation.entries.map(entry => {
        const amount = formatUsdt(entry.allocated_amount);
        const ratio = entry.allocated_ratio != null
            ? (parseFloat(entry.allocated_ratio) * 100).toFixed(0) + '%'
            : '--';
        // 占用比 = 该策略持仓保证金 / 分配金额，由后台持仓对账任务落库
        const occ = entry.occupied_ratio != null
            ? (parseFloat(entry.occupied_ratio) * 100).toFixed(1) + '%'
            : '--';
        // 占用金额 = 该策略当前实际占用的保证金（可能为 0 或 null，null 时 formatUsdt 显示 '--'）
        const occupiedAmount = entry.occupied_amount != null ? formatUsdt(entry.occupied_amount) : '--';
        return `<div class="allocation-row">
            <span class="allocation-name">${escapeHtml(entry.strategy_name || '--')}</span>
            <span class="allocation-rank">#${entry.rank != null ? entry.rank : '-'}</span>
            <span class="allocation-ratio">${ratio}</span>
            <span class="allocation-amount">${amount}</span>
            <span class="allocation-occupied">${occupiedAmount}</span>
            <span class="allocation-return occupied">${occ}</span>
        </div>`;
    }).join('');
    container.innerHTML = `<div class="allocation-head">${head}</div>
        <div class="allocation-table">
            <div class="allocation-thead">
                <span>策略</span><span>排名</span><span>分配比例</span><span>分配金额</span><span>占用金额</span><span>占用比</span>
            </div>
            ${rows}
        </div>`;
}

/**
 * 渲染最近优化建议（状态与 ai_tuner 周度调优结果一致）
 * status: success=已调整 / skip=无需调整 / error=异常，见后端 _get_recent_suggestions
 */
function renderSuggestions(container, suggestions) {
    if (!container) return;
    if (!suggestions || suggestions.length === 0) {
        container.innerHTML = '<div class="ai-empty">暂无建议</div>';
        return;
    }
    const statusMap = {
        success: { label: '已调整', cls: 'tag-applied' },
        skip:    { label: '无需调整', cls: 'tag-skip' },
        error:   { label: '异常', cls: 'tag-rejected' },
    };
    container.innerHTML = suggestions.map(sg => {
        const st = statusMap[sg.status] || { label: sg.status || '--', cls: 'tag-skip' };
        const adjustments = (sg.adjustments && sg.adjustments.length)
            ? sg.adjustments.map(escapeHtml).join(' · ')
            : '--';
        return `<div class="suggestion-row">
            <div class="suggestion-head">
                <span class="suggestion-name">${escapeHtml(sg.strategy_name || sg.strategy_id || '--')}</span>
                <span class="suggestion-time">${formatDateTime(sg.created_at)}</span>
            </div>
            <div class="suggestion-adjustments">${adjustments}</div>
            <div class="suggestion-foot">
                <span class="tag ${st.cls}">${st.label}</span>
            </div>
        </div>`;
    }).join('');
}

/**
 * 加载风控数据（持仓占用 / 阈值预警 / 止损统计）
 */
async function loadRisk() {
    const totalEl = document.querySelector('#risk-total-margin');
    if (!totalEl) return;

    try {
        const data = await api.getRisk();
        renderRisk(data);
    } catch (error) {
        console.warn('风控加载失败:', error);
        totalEl.textContent = '--';
        const limitEl = document.querySelector('#risk-margin-limit');
        if (limitEl) limitEl.textContent = '--';
    }
}

/**
 * 渲染风控数字卡 + 占用率进度条 + 预警
 */
function renderRisk(data) {
    const setText = (id, text) => {
        const el = document.querySelector(id);
        if (el) el.textContent = text;
    };
    // 进度条颜色：threshold_exceeded 红色 / approaching_threshold 橙色 / 否则绿色（阈值由后端配置判定，前端不硬编码）
    const barCls = data.threshold_exceeded ? 'bar-danger' : (data.approaching_threshold ? 'bar-warn' : 'bar-normal');
    const setBar = (id, pct) => {
        const bar = document.querySelector(id);
        if (!bar) return;
        const safePct = (pct == null || isNaN(pct)) ? 0 : Math.max(0, Math.min(100, pct));
        bar.style.width = safePct + '%';
        bar.className = 'progress-bar ' + barCls;
    };

    setText('#risk-total-margin', formatUsdt(data.total_position_margin));

    // 持仓上限：为空（null）时显示 "--" 并提示未配置
    if (data.margin_limit == null) {
        setText('#risk-margin-limit', '--');
        const sub = document.querySelector('#risk-margin-limit-sub');
        if (sub) sub.textContent = '未配置持仓上限';
    } else {
        setText('#risk-margin-limit', formatUsdt(data.margin_limit));
        const sub = document.querySelector('#risk-margin-limit-sub');
        if (sub) sub.textContent = 'USDT';
    }

    if (data.limit_occupancy == null) {
        setText('#risk-limit-occupancy', '--');
        setBar('#risk-limit-bar', 0);
    } else {
        setText('#risk-limit-occupancy', data.limit_occupancy.toFixed(1) + '%');
        setBar('#risk-limit-bar', data.limit_occupancy);
    }

    if (data.equity_ratio_occupancy == null) {
        setText('#risk-equity-occupancy', '--');
        setBar('#risk-equity-bar', 0);
    } else {
        setText('#risk-equity-occupancy', data.equity_ratio_occupancy.toFixed(1) + '%');
        setBar('#risk-equity-bar', data.equity_ratio_occupancy);
    }

    setText('#risk-available-margin', data.available_margin != null ? formatUsdt(data.available_margin) : '--');
    setText('#risk-stop-count', data.recent_stop_count != null ? data.recent_stop_count.toLocaleString() : '0');

    renderRiskWarnings(data);
    startPositionCountdown(data.refresh_info);
}

/**
 * 对账周期到点后刷新页面数据
 *
 * 持仓对账由后端周期性发起（写入最新持仓快照）；前端倒计时归零即代表当前对账周期
 * 结束、下一周期对账开始。此时全页面数据重新加载一次：总览（含总盈亏）/趋势图/策略卡/
 * 账户净资产/时间戳（loadData），以及 AI 监控 / 风控，让页面展示对账后的最新数据。
 * refresh_info 会在响应中带回新的 refresh_in，倒计时随之重新对齐。
 * 用 inFlight 标志防止刷新与页面初始加载并发时叠加请求。
 */
let cycleRefreshInFlight = false;
// 对账归零触发的周期刷新期间，禁止用后端 refresh_in 覆盖当前倒计时，
// 从而让倒计时以前端固定周期（interval）递减，避免归零后出现 5:00→3:00 跳变。
let suppressCountdownReset = false;
async function refreshOnCycleEnd() {
    if (cycleRefreshInFlight) return;
    cycleRefreshInFlight = true;
    suppressCountdownReset = true;
    try {
        await loadData();                                    // 总览/趋势/策略卡/净资产/时间戳
        await Promise.all([loadAiMonitor(), loadRisk(), loadGridSubaccount()]);
    } finally {
        cycleRefreshInFlight = false;
        suppressCountdownReset = false;
    }
}

/**
 * 启动持仓数据刷新倒计时（标记冷却时间，显示距下次更新剩余时长）
 * 以后端 refresh_info（refresh_interval / refresh_in）为起始种子，客户端每秒递减，
 * 归零后按下个周期对齐并刷新页面数据；重复调用会清理上一次定时器（幂等）。
 */
let positionRefreshTimer = null;
function startPositionCountdown(refreshInfo) {
    const el = document.querySelector('#position-refresh-countdown');
    if (!el || !refreshInfo) return;
    // 周期刷新（归零触发）期间：保留现有固定周期倒计时，不用 refresh_in 重置，
    // 避免归零时从新值（通常不足一周期）重新起跳造成时间跳变。
    if (suppressCountdownReset && positionRefreshTimer) return;
    const interval = parseInt(refreshInfo.refresh_interval, 10) || 300;
    let remaining = parseInt(refreshInfo.refresh_in, 10);
    if (isNaN(remaining) || remaining < 0) remaining = interval;

    if (positionRefreshTimer) clearInterval(positionRefreshTimer);
    const render = () => {
        const mm = String(Math.floor(Math.max(remaining, 0) / 60)).padStart(2, '0');
        const ss = String(Math.max(remaining, 0) % 60).padStart(2, '0');
        el.textContent = `持仓 · ${mm}:${ss} 后更新`;
    };
    render();
    positionRefreshTimer = setInterval(() => {
        remaining -= 1;
        if (remaining <= 0) {
            remaining = interval;      // 对齐下一个对账周期
            refreshOnCycleEnd();       // 到点刷新页面数据（展示对账后最新持仓快照）
        }
        render();
    }, 1000);
}

/**
 * 渲染风控预警区（超限 / 逼近阈值 / 大额回撤；阈值均来自后端配置，不硬编码）
 */
function renderRiskWarnings(data) {
    const container = document.querySelector('#risk-warnings');
    if (!container) return;
    const warnings = [];

    if (data.threshold_exceeded) {
        warnings.push('<span class="warn-item warn-danger">⚠️ 持仓占用已超阈值，请注意风控</span>');
    } else if (data.approaching_threshold) {
        warnings.push('<span class="warn-item warn-warn">⚠️ 持仓占用逼近阈值，请留意</span>');
    }

    if (data.drawdown_pct != null && data.daily_drawdown_pct != null
        && data.drawdown_pct >= data.daily_drawdown_pct) {
        warnings.push(`<span class="warn-item warn-danger">⚠️ 大额回撤 ${data.drawdown_pct.toFixed(1)}%</span>`);
    }

    container.innerHTML = warnings.join(' ');
}

/**
 * 格式化 USDT 金额（保留 2 位小数，千分位）
 */
function formatUsdt(value) {
    const num = parseFloat(value);
    if (isNaN(num)) return '--';
    return num.toLocaleString('zh-CN', {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2
    });
}

/**
 * 格式化带符号百分比，如 "+2.4%" / "-1.3%"
 */
function formatSignedNumber(value, decimals = 1) {
    const num = parseFloat(value);
    if (isNaN(num)) return '--';
    const sign = num > 0 ? '+' : '';
    return sign + num.toFixed(decimals) + '%';
}

/**
 * 格式化时间：YYYY-MM-DD HH:mm
 */
function formatDateTime(isoStr) {
    if (!isoStr) return '--';
    const d = new Date(isoStr);
    if (isNaN(d.getTime())) return isoStr;
    const pad = (n) => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/**
 * 转义 HTML，防止注入
 */
function escapeHtml(str) {
    return String(str ?? '').replace(/[&<>"']/g, (c) => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[c]));
}

/**
 * 更新时间戳
 */
function updateTimestamp() {
    const timeElement = document.querySelector('.update-time .value');
    const now = new Date();
    timeElement.textContent = now.toLocaleString('zh-CN', {
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit'
    });
}

/**
 * 显示加载状态
 */
function showLoading() {
    document.querySelectorAll('.stat-value, .strategy-metric .value').forEach(el => {
        el.classList.add('updating');
    });
}

/**
 * 隐藏加载状态
 */
function hideLoading() {
    document.querySelectorAll('.stat-value, .strategy-metric .value').forEach(el => {
        el.classList.remove('updating');
    });
}

/**
 * 显示错误
 */
function showError(message) {
    hideLoading();
    alert(`数据加载失败: ${message}`);
}

// 页面加载完成后初始化
document.addEventListener('DOMContentLoaded', init);
