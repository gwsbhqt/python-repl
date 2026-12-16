(() => {
    'use strict';
    const comparisons = data.comparisons || [];
    const hosts = ['dsh', 'agy'];
    const pickers = new Map();
    const selection = new Map();
    const numeric = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 });
    const compact = new Intl.NumberFormat('zh-CN', { notation: 'compact', maximumFractionDigits: 1 });
    const sections = [
        ['交付与引导', ['passed', 'pass_rate', 'completed_turns', 'repl_used_turns', 'format_passed', 'format_failures']],
        ['耗时与工作量', ['elapsed_s', 'model_steps', 'tool_actions', 'exact_repeat_tool_calls', 'native_exact_repeat_tool_calls']],
        ['错误与恢复', ['tool_errors', 'tool_error_turns', 'tool_error_turn_rate', 'recovered_tool_error_turns', 'post_handoff_passed']],
        ['输入、输出与缓存', ['input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_read_share', 'cache_write_tokens']]
    ];
    const names = {
        passed: '正式通过', pass_rate: '正式通过率', completed_turns: '已完成的回合',
        repl_used_turns: '用过持久 Python 工具的回合', format_passed: '按规定格式交卷', format_failures: '交卷格式不符',
        elapsed_s: '累计耗时', model_steps: '模型步数', tool_actions: '顶层工具调用',
        exact_repeat_tool_calls: '完全同参重复调用（公开原文）', native_exact_repeat_tool_calls: '完全同参重复调用（原始参数编号）',
        tool_errors: '工具报告的错误', tool_error_turns: '出现工具错误的回合', tool_error_turn_rate: '出现工具错误的回合占比',
        recovered_tool_error_turns: '工具报错后仍交付通过', post_handoff_passed: '更换进程后的首轮交付通过',
        input_tokens: '输入 token（宿主原报）', output_tokens: '输出 token', cache_read_tokens: '缓存读取 token',
        cache_read_share: '缓存读取占总输入', cache_write_tokens: '缓存写入 token'
    };
    const titleOf = key => names[key] || metrics[key]?.[0] || key;
    const metricKey = () => $('overview-metric').value;
    const scopeKey = () => $('overview-scope').value;
    const valueOf = (entry, key) => Number.isFinite(entry?.values?.[key]) ? entry.values[key] : null;
    const short = hash => /^[a-f\d]{12,}$/i.test(hash || '') ? hash.slice(0, 8) : hash || '版本未记录';
    const unitOf = key => key.endsWith('_rate') || key === 'cache_read_share' ? '%' : metrics[key]?.[1] || '';
    function formatted(key, value, unit = true) {
        if (!Number.isFinite(value)) return '未知';
        const suffix = unitOf(key);
        return numeric.format(value) + (unit && suffix ? (suffix === '%' ? '%' : ' ' + suffix) : '');
    }
    function versionsFor(host) {
        return comparisons.filter(series => series.host === host && series.scope === scopeKey());
    }
    function newestBatch(series) {
        const latest = series.points.filter(p => p.run_ids?.length).at(-1);
        return data.batches.lastIndexOf(latest?.batch || series.baseline?.batch);
    }
    function chosenSeries(host) {
        const choices = versionsFor(host);
        return choices.find(s => s.series_id === pickers.get(host + '/' + scopeKey())) ||
            choices.reduce((latest, s) => !latest || newestBatch(s) >= newestBatch(latest) ? s : latest, null);
    }
    function activeIndex(series) {
        if (!series?.points.length) return -1;
        if (selection.has(series.series_id)) return selection.get(series.series_id);
        for (let i = series.points.length - 1; i >= 0; i--) {
            if (series.points[i].run_ids?.length) return i;
        }
        return series.points.length - 1;
    }
    function pointFor(series) { return series?.points[activeIndex(series)]; }
    function runSources(entry) {
        const sources = [];
        for (const id of entry?.run_ids || []) {
            const row = runs.find(r => r.id === id && data.batches[r.batch] === entry.batch);
            if (row) sources.push(row);
        }
        return sources;
    }
    function openTurn(run, n) {
        $('host').value = run.host;
        $('campaign').value = run.campaign;
        chooseScope();
        selectRun(run);
        activeTurn = n;
        turns();
        $('detail').scrollIntoView({ block: 'start' });
        $('detail').tabIndex = -1;
        $('detail').focus({ preventScroll: true });
    }
    function svgChild(parent, tag, attributes, text) {
        const child = document.createElementNS('http://www.w3.org/2000/svg', tag);
        for (const [name, value] of Object.entries(attributes || {})) child.setAttribute(name, value);
        if (text != null) child.textContent = text;
        parent.appendChild(child);
        return child;
    }
    function versionSummary(point, key) {
        return point ? `${point.batch} · ${short(point.commit)} · ${titleOf(key)} ${formatted(key, valueOf(point, key))}` : '本组尚无正式 REPL 测量';
    }
    function chart(card, series, key, versionSelect) {
        const points = series.points;
        const baseline = valueOf(series.baseline, key);
        const values = points.map(p => valueOf(p, key));
        const range = values.filter(Number.isFinite);
        if (baseline !== null) range.push(baseline);
        const legend = add(card, 'div', 'plot-legend');
        const candidateLabel = add(legend, 'span', 'dot-key', 'REPL ');
        const candidateValue = add(candidateLabel, 'strong');
        add(legend, 'span', series.reference_review ? '' : 'line-key', (series.reference_review ? '本批标准 ' : '首次标准 ') + formatted(key, baseline));
        const frame = add(card, 'div', 'plot-scroll');
        const width = Math.max(460, 68 + points.length * 99), left = 52, right = width - 20;
        const top = 15, bottom = 115, fullHeight = 164;
        const svg = svgChild(frame, 'svg', { viewBox: `0 0 ${width} ${fullHeight}`, 'aria-label': series.host.toUpperCase() + ' · ' + titleOf(key), role: 'group' });
        if (points.length > 4) svg.style.minWidth = width + 'px';
        const high = range.reduce((highest, value) => Math.max(highest, value), 1);
        const order = 10 ** Math.floor(Math.log10(high));
        const ymax = unitOf(key) === '%' ? 100 : Math.ceil(high / order * 2) * order / 2;
        const x = i => points.length <= 1 ? (left + right) / 2 : left + 12 + (right - left - 24) * i / (points.length - 1);
        const y = v => bottom - (bottom - top) * v / ymax;
        for (const tick of [0, ymax / 2, ymax]) {
            const pos = y(tick);
            svgChild(svg, 'line', { x1: left, x2: right, y1: pos, y2: pos, class: 'grid-line' });
            svgChild(svg, 'text', { x: left - 7, y: pos + 4, 'text-anchor': 'end', class: 'axis-label' }, compact.format(tick) + (unitOf(key) === '%' ? '%' : ''));
        }
        if (!series.reference_review && baseline !== null) svgChild(svg, 'line', { x1: left, x2: right, y1: y(baseline), y2: y(baseline), class: 'baseline-line' });
        let path = '', connected = false;
        for (const [i, value] of values.entries()) {
            if (value === null) { connected = false; continue; }
            path += `${connected ? ' L' : ' M'}${x(i)},${y(value)}`;
            connected = true;
        }
        if (!series.reference_review && path) svgChild(svg, 'path', { d: path.trim(), class: 'version-line' });
        const readout = add(card, 'div', 'plot-readout');
        readout.setAttribute('aria-live', 'polite');
        const markers = new Map();
        function describePoint(i) { readout.textContent = versionSummary(points[i], key); }
        function setPoint(i, userSelected) {
            if (userSelected) selection.set(series.series_id, i);
            if (versionSelect) versionSelect.value = String(i);
            for (const [index, marker] of markers) {
                marker.setAttribute('aria-pressed', String(index === i));
                marker.querySelector('.selection-ring').style.visibility = index === i ? 'visible' : 'hidden';
            }
            candidateValue.textContent = formatted(key, values[i]);
            describePoint(i);
            if (userSelected) { renderMatrix(); renderFailures(); }
        }
        for (const [i, point] of points.entries()) {
            const px = x(i), value = values[i];
            const anchor = points.length < 2 ? 'middle' : i === 0 ? 'start' : i === points.length - 1 ? 'end' : 'middle';
            svgChild(svg, 'text', { x: px, y: 138, 'text-anchor': anchor, class: 'axis-label' }, short(point.commit));
            svgChild(svg, 'text', { x: px, y: 154, 'text-anchor': anchor, class: 'axis-label' }, point.batch);
            if (value === null) {
                svgChild(svg, 'text', { x: px, y: 79, 'text-anchor': anchor, class: 'missing-label' }, '缺测');
                continue;
            }
            const py = y(value);
            const mark = svgChild(svg, 'g', { class: 'chart-point', role: 'button', tabindex: '0', 'data-index': i, 'aria-label': versionSummary(point, key) });
            svgChild(mark, 'title', {}, versionSummary(point, key));
            svgChild(mark, 'circle', { cx: px, cy: py, r: 8.5, class: 'selection-ring' });
            svgChild(mark, 'circle', { cx: px, cy: py, r: 5.2, class: 'marker' });
            svgChild(mark, 'circle', { cx: px, cy: py, r: 13, class: 'point-hit' });
            mark.onpointerenter = mark.onfocus = () => describePoint(i);
            mark.onpointerleave = mark.onblur = () => describePoint(activeIndex(series));
            mark.onclick = () => setPoint(i, true);
            mark.onkeydown = event => {
                if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); setPoint(i, true); }
            };
            markers.set(i, mark);
        }
        setPoint(activeIndex(series), false);
        if (versionSelect) versionSelect.onchange = () => {
            const i = Number(versionSelect.value);
            setPoint(i, true);
            if (points.length > 4) frame.scrollLeft = x(i) / width * frame.scrollWidth - frame.clientWidth / 2;
        };
        if (points.length > 4) requestAnimationFrame(() => { frame.scrollLeft = x(activeIndex(series)) / width * frame.scrollWidth - frame.clientWidth / 2; });
        if (series.reference_review) return;
        const unique = new Set(points.filter((_, i) => values[i] !== null).map(p => p.commit));
        if (!unique.size) add(card, 'p', 'plot-note', '这一指标还没有有值的 REPL 测量。');
        else if (unique.size === 1) add(card, 'p', 'plot-note', '目前有 1 个正式版本的实测值。下个可比版本加入后即可观察变化。');
        else if (values.includes(null)) add(card, 'p', 'plot-note', '缺测的版本保留在横轴上，曲线在这里断开。');
    }
    function renderPlot(host, parent) {
        const card = add(parent, 'article', 'plot-card');
        card.dataset.host = host;
        const top = add(card, 'div', 'plot-top');
        add(top, 'h3', '', host.toUpperCase());
        const series = chosenSeries(host);
        if (!series) { add(card, 'p', 'plot-note', '该宿主在此范围还没有测量。'); return; }
        add(top, 'p', '', series.model);
        if (series.reference_review)
            showReferenceReview(add(card, 'p', 'notice'), host, series.reference_review);
        const controls = el('div', 'plot-controls');
        const choices = versionsFor(host);
        if (choices.length > 1) {
            const lab = add(controls, 'label', '', '比较条件');
            const select = add(lab, 'select');
            for (const item of choices) opt(select, item.series_id, item.label);
            select.value = series.series_id;
            select.onchange = () => { pickers.set(host + '/' + scopeKey(), select.value); renderOverview(); };
        }
        let versionSelect;
        if (series.points.length > 1) {
            const lab = add(controls, 'label', '', '对照表中的 REPL 版本');
            versionSelect = add(lab, 'select');
            series.points.forEach((p, i) => opt(versionSelect, i, p.batch + ' · ' + short(p.commit)));
        }
        chart(card, series, metricKey(), versionSelect);
        if (controls.children.length) card.appendChild(controls);
    }
    function selectMetric(key) {
        $('overview-metric').value = key;
        renderOverview();
        $('versions').scrollIntoView({ block: 'start' });
        $('overview-metric').focus({ preventScroll: true });
    }
    function renderMatrix() {
        const table = $('mode-matrix');
        clean(table);
        const head = add(table, 'thead');
        const hostsLine = add(head, 'tr');
        const title = add(hostsLine, 'th', '', '指标');
        title.rowSpan = 2;
        title.scope = 'col';
        const modesLine = add(head, 'tr');
        const columns = [];
        for (const host of hosts) {
            const series = chosenSeries(host), point = pointFor(series);
            const historical = Boolean(series?.reference_review);
            const previous = !historical && series?.points.slice(0, activeIndex(series)).reverse().find(p =>
                p.status === 'completed' && p.commit !== point?.commit);
            const group = add(hostsLine, 'th', '', host.toUpperCase() + (historical ? ' · 历史分' : ''));
            group.colSpan = 2; group.scope = 'colgroup';
            for (const [modeName, entry] of [[historical ? '本批标准' : '固定标准', series?.baseline], ['Python REPL', point]]) {
                const th = add(modesLine, 'th', '', modeName);
                th.scope = 'col';
                add(th, 'span', 'matrix-subtitle', entry ? (entry.commit ? short(entry.commit) + ' · ' : '') + entry.batch : '本组无记录');
                if (modeName === 'Python REPL' && previous) add(th, 'span', 'matrix-subtitle', '上版 ' + short(previous.commit));
                columns.push({ entry, previous, baseline: series?.baseline, showDelta: modeName === 'Python REPL' && !historical });
            }
        }
        const groups = sections.map(([name, keys]) => [name, keys.filter(k => k in metrics)]);
        const covered = new Set(groups.flatMap(([, keys]) => keys));
        const extra = Object.keys(metrics).filter(k => !covered.has(k));
        if (extra.length) groups.push(['其他已记录指标', extra]);
        for (const [name, keys] of groups) {
            if (!keys.length) continue;
            const body = add(table, 'tbody');
            const band = add(add(body, 'tr', 'matrix-group'), 'th', '', name);
            band.scope = 'rowgroup'; band.colSpan = 5;
            for (const key of keys) {
                const tr = add(body, 'tr'); tr.dataset.metric = key;
                const th = add(tr, 'th'); th.scope = 'row';
                const button = add(th, 'button', 'metric-choice', titleOf(key) + (key === 'elapsed_s' ? '（秒）' : ''));
                button.type = 'button'; button.setAttribute('aria-pressed', String(key === metricKey()));
                button.title = '在版本趋势中查看' + titleOf(key); button.onclick = () => selectMetric(key);
                for (const col of columns) {
                    const value = valueOf(col.entry, key);
                    const td = add(tr, 'td', '', formatted(key, value, unitOf(key) === '%'));
                    if (!col.showDelta || value === null) continue;
                    for (const [label, ref] of [['较标准', col.baseline], ['较上版', col.previous]]) {
                        const reference = valueOf(ref, key);
                        if (reference === null) continue;
                        const diff = value - reference;
                        const change = (diff > 0 ? '+' : diff < 0 ? '−' : '') + numeric.format(Math.abs(diff)) + (unitOf(key) === '%' ? ' 个百分点' : '');
                        if (diff || col.previous) add(td, 'span', 'delta-value', label + ' ' + change);
                    }
                }
            }
        }
    }
    function renderFailures() {
        const list = $('failure-list'); clean(list);
        const sources = new Set();
        for (const host of hosts) {
            const series = chosenSeries(host);
            for (const entry of [series?.baseline, pointFor(series)]) for (const row of runSources(entry)) sources.add(row);
        }
        let graded = 0, failed = 0;
        const buckets = new Map();
        for (const row of sources) {
            for (const t of row.turns) {
                if (typeof t.passed !== 'boolean') continue;
                graded++;
                if (t.passed) continue;
                failed++;
                const diagnosis = t.diagnosis;
                const category = diagnosis?.category || (t.format_passed === 0 ? 'format_unreviewed' : 'other_failure');
                if (!buckets.has(category)) buckets.set(category, []);
                buckets.get(category).push({ row, turn: t, diagnosis });
            }
        }
        $('failure-summary').textContent = !graded ? '当前选择还没有已判分的回合。' : `当前对照包含 ${graded} 份已判答卷，${graded - failed} 份通过，${failed} 份未通过。`;
        const labels = { content_pass: '格式失分，内容复判通过', content_fail: '格式失分，内容复判也未通过', missing_snapshot: '缺当轮文件，内容无法复判', invalid_object: '答案本身无法解析', format_unreviewed: '格式不符，尚无内容复判', other_failure: '正式判分未通过' };
        const order = [...new Set([...Object.keys(labels), ...buckets.keys()])];
        for (const key of order) {
            const items = buckets.get(key);
            if (!items) continue;
            const item = items.find(i => i.diagnosis?.example) || items[0];
            const { row, turn, diagnosis } = item;
            const section = add(list, 'div', 'reason-row');
            add(section, 'div', 'reason-count', `${items.length} 份 · ${labels[key] || diagnosis?.label || '其他失分'}`);
            add(section, 'p', '', diagnosis?.detail || turn.reasons?.[0] || '原判回执未提供具体原因。');
            const text = `${row.host.toUpperCase()} ${mode(row)} ${row.campaign}${String(turn.turn).padStart(2, '0')}`;
            const link = add(section, 'button', '', `查看 ${text} ↗`); link.type = 'button'; link.onclick = () => openTurn(row, turn.turn);
        }
    }
    function renderOverview() {
        const grid = $('version-plots'); clean(grid);
        hosts.forEach(host => renderPlot(host, grid));
        renderMatrix(); renderFailures();
    }
    opt($('overview-scope'), 'all', '全部三项工作流');
    for (const [key, campaign] of Object.entries(data.campaigns)) opt($('overview-scope'), key, key + ' · ' + campaign.name);
    for (const key of Object.keys(metrics)) opt($('overview-metric'), key, titleOf(key));
    $('overview-metric').value = 'elapsed_s' in metrics ? 'elapsed_s' : Object.keys(metrics)[0];
    $('overview-scope').onchange = $('overview-metric').onchange = renderOverview;
    renderOverview();
})();
