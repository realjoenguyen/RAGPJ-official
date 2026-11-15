// Render the flag filter list from either flag-labels (fast) or flag-summary (full) data
const MIN_COMPLETED_FLAG_RUNS = 3;
let flagSummaryRequestSeq = 0;

function _getFlagGroupCompletedRunCount(group) {
    if (!group) return null;
    if (typeof group.completed_runs === 'number' && Number.isFinite(group.completed_runs)) {
        return group.completed_runs;
    }
    if (
        Array.isArray(group.runs) &&
        typeof group.n_runs === 'number' &&
        Number.isFinite(group.n_runs)
    ) {
        return group.n_runs;
    }
    if (!Array.isArray(group.runs)) return null;
    return group.runs.filter(run => run && run.is_complete === true).length;
}

function _renderFlagFilterList(groups) {
    const container = document.getElementById('flag-filter-list');
    if (!container) return;

    if (!groups || groups.length === 0) {
        selectedFlagFilter = null;
        container.innerHTML = '<div class="run-list-empty">No runs</div>';
        return;
    }
    // Reset flag filter if selected flag doesn't exist in new config
    if (selectedFlagFilter !== null && !groups.some(g => g.label === selectedFlagFilter)) {
        selectedFlagFilter = null;
    }
    container.innerHTML = '';

    // "All" option
    const allItem = document.createElement('div');
    allItem.className = 'run-list-item' + (selectedFlagFilter === null ? ' selected' : '');
    allItem.textContent = 'All';
    allItem.addEventListener('click', () => {
        const previousRunId = currentRunId;
        selectedFlagFilter = null;
        preferMostRecentRunOnNextSelection = true;
        pendingAutoChangeRun = true;
        _updateFlagFilterSelection();
        const selectionChanged = updateRunSelect();
        if (currentRunId) {
            maybeCommitPendingAutoRunChange(selectionChanged, previousRunId);
        }
        fetchFlagSummary();
        refreshVisibleRunSummaries();
    });
    container.appendChild(allItem);

    // One row per flag group
    groups.forEach(g => {
        const item = document.createElement('div');
        item.className = 'run-list-item' + (selectedFlagFilter === g.label ? ' selected' : '');
        const completedRunCount = _getFlagGroupCompletedRunCount(g);
        const titleLines = [];
        if (
            completedRunCount !== null &&
            completedRunCount < MIN_COMPLETED_FLAG_RUNS
        ) {
            item.className += ' flag-filter-underfilled';
            titleLines.push(`Only ${completedRunCount} completed runs`);
        }
        if (g.runs) {
            titleLines.push(...g.runs.map(r => `${r.run_id}: ${r.score}/${r.total} (${r.pct}%)`));
        }
        if (titleLines.length > 0) {
            item.title = titleLines.join('\n');
        }
        const label = document.createElement('span');
        label.textContent = g.label;
        item.appendChild(label);
        item.addEventListener('click', () => {
            const previousRunId = currentRunId;
            selectedFlagFilter = g.label;
            _clearArgFiltersHidingGroup(g.label);
            _updateFlagFilterSelection();
            const selectionChanged = updateRunSelect();
            if (selectionChanged && currentRunId && currentRunId !== previousRunId) {
                changeRun();
            }
            fetchFlagSummary();
            refreshVisibleRunSummaries();
        });
        container.appendChild(item);
    });
    _updateFlagFilterGraying();
}

function _getFlagSummaryRunIds(configKey) {
    const selectedFilters = typeof selectedArgFilters === 'object' ? selectedArgFilters : {};
    const hasArgFilter = Object.values(selectedFilters).some(Boolean);
    const hasFlagFilter = typeof selectedFlagFilter !== 'undefined' && selectedFlagFilter !== null;
    if (!hasArgFilter && !hasFlagFilter) return null;
    if (
        !configKey ||
        typeof availableRunsConfigKey === 'undefined' ||
        availableRunsConfigKey !== configKey ||
        typeof availableRuns === 'undefined' ||
        !Array.isArray(availableRuns) ||
        typeof flagLabelByRunId === 'undefined' ||
        !(flagLabelByRunId instanceof Map) ||
        flagLabelByRunId.size === 0
    ) {
        return null;
    }
    if (hasArgFilter && (
        typeof argFilterConfigKey === 'undefined' ||
        argFilterConfigKey !== configKey ||
        typeof argFilterData === 'undefined' ||
        !argFilterData ||
        !Array.isArray(argFilterData.runs)
    )) {
        return null;
    }

    const argMatchIds = hasArgFilter ? _getArgFilterMatchingRunIds() : null;
    if (hasArgFilter && !argMatchIds) return null;
    return availableRuns
        .filter(run => run && typeof run.run_id === 'string')
        .filter(run => (
            !hasFlagFilter || flagLabelByRunId.get(run.run_id) === selectedFlagFilter
        ))
        .filter(run => !argMatchIds || argMatchIds.has(run.run_id))
        .map(run => run.run_id)
        .filter((runId, index, runIds) => runIds.indexOf(runId) === index)
        .sort();
}

function _flagSummaryRunScopeKey(runIds) {
    return runIds === null ? null : runIds.join(',');
}

function _argFilterScopeKey() {
    const selected = typeof selectedArgFilters === 'object' && selectedArgFilters ? selectedArgFilters : {};
    return JSON.stringify(Object.entries(selected).filter(([, v]) => v).sort());
}

function _mergePartialFlagSummary(data, requestRunIds, requestConfigKey) {
    if (!data || !Array.isArray(data.groups)) return data;
    // Counts are only comparable under the same arg filters: a flag click that
    // clears arg filters must not reuse rows counted under the stricter ones.
    // An unscoped response counts every run: it is the no-arg-filter scope.
    if (requestRunIds === null) return { ...data, argScopeKey: '[]' };
    const argScopeKey = _argFilterScopeKey();

    const labels = new Set();
    const previous = new Map();
    if (
        flagSummaryConfigKey === requestConfigKey &&
        flagSummaryData &&
        flagSummaryData.argScopeKey === argScopeKey
    ) {
        (flagSummaryData.groups || []).forEach(group => {
            if (group && typeof group.label === 'string') {
                labels.add(group.label);
                previous.set(group.label, group);
            }
        });
    }
    if (flagLabelByRunId instanceof Map) {
        for (const label of flagLabelByRunId.values()) labels.add(label);
    }
    // A label the request covered (every label without a flag filter, else
    // the selected one) but got no row for has no completed run in scope:
    // completed_runs 0 makes it red, and no runs array keeps the run selector
    // on availableRuns. A flag filter leaves the other flags out: keep what is
    // known of them.
    const flagScoped = typeof selectedFlagFilter !== 'undefined' && selectedFlagFilter !== null;
    const groupsByLabel = new Map([...labels].map(label => [label,
        flagScoped && label !== selectedFlagFilter
            ? (previous.get(label) || { label })
            : { label, completed_runs: 0 }]));
    data.groups.forEach(group => {
        if (group && typeof group.label === 'string') groupsByLabel.set(group.label, group);
    });
    return { ...data, argScopeKey, groups: [...groupsByLabel.values()] };
}

// Fast: fetch just flag labels (no scoring) and render the filter list immediately
function fetchFlagLabels(options = {}) {
    const config = options.config || getActiveConfigurationSelection();
    const requestGeneration = options.generation ?? null;
    const requestConfigKey = getConfigKey(config);
    const container = document.getElementById('flag-filter-list');
    if (!container) return Promise.resolve({ labels: [] });
    if (!isConfigComplete(config)) {
        _clearFlagLabelIndex();
        container.innerHTML = '<div class="run-list-empty">Select a config</div>';
        return Promise.resolve({ labels: [] });
    }
    const params = new URLSearchParams();
    params.set('action_space', config.action_space);
    params.set('observation_type', config.observation_type);
    params.set('model_name', config.model_name);
    const urlConfig = getConfigFromURL();
    if (urlConfig.no_googledrive === false) params.set('no_googledrive', '0');

    return fetch(`/api/flag-labels?${params.toString()}`)
        .then(r => r.json())
        .then(data => {
            if (isStaleConfigResponse(requestGeneration, requestConfigKey)) {
                return data;
            }
            updateSidebarDataCache(requestConfigKey, { flagLabels: data.labels || [] });
            _indexFlagLabelGroups(data.labels || []);
            // Only render if full flag summary hasn't already arrived
            if (flagSummaryConfigKey !== requestConfigKey) {
                _renderFlagFilterList(data.labels || []);
            }
            return data;
        })
        .catch(() => {
            // Don't clobber — full summary fetch may still succeed
            return { labels: [] };
        });
}

// Fetch flag-based score summary and populate the flag filter list
function fetchFlagSummary(options = {}) {
    const config = options.config || getActiveConfigurationSelection();
    const requestGeneration = options.generation ?? null;
    const requestConfigKey = getConfigKey(config);
    const requestSeq = ++flagSummaryRequestSeq;
    const container = document.getElementById('flag-filter-list');
    if (!container) return Promise.resolve({ groups: [] });
    if (!isConfigComplete(config)) {
        flagSummaryData = null;
        flagSummaryConfigKey = null;
        _clearFlagLabelIndex();
        container.innerHTML = '<div class="run-list-empty">Select a config</div>';
        return Promise.resolve({ groups: [] });
    }
    const params = new URLSearchParams();
    params.set('action_space', config.action_space);
    params.set('observation_type', config.observation_type);
    params.set('model_name', config.model_name);
    const urlConfig = getConfigFromURL();
    if (urlConfig.no_googledrive === false) params.set('no_googledrive', '0');
    const requestRunIds = _getFlagSummaryRunIds(requestConfigKey);
    if (requestRunIds !== null) params.set('run_ids', requestRunIds.join(','));
    const requestScopeKey = _flagSummaryRunScopeKey(requestRunIds);
    const responseIsStale = () => (
        requestSeq !== flagSummaryRequestSeq ||
        isStaleConfigResponse(requestGeneration, requestConfigKey) ||
        requestRunIds !== null &&
        _flagSummaryRunScopeKey(_getFlagSummaryRunIds(requestConfigKey)) !== requestScopeKey
    );

    return fetch(`/api/flag-summary?${params.toString()}`)
        .then(r => r.json())
        .then(data => {
            if (responseIsStale()) {
                return data;
            }
            const appliedData = _mergePartialFlagSummary(
                data,
                requestRunIds,
                requestConfigKey,
            );
            flagSummaryData = appliedData;
            flagSummaryConfigKey = requestConfigKey;
            if (requestRunIds === null) {
                updateSidebarDataCache(requestConfigKey, { flagSummary: appliedData });
                _indexFlagLabelGroups(data.groups || []);
            }
            _renderFlagFilterList(appliedData.groups || []);
            const previousRunId = currentRunId;
            const selectionChanged = updateRunSelect();
            maybeCommitPendingAutoRunChange(selectionChanged, previousRunId);
            return appliedData;
        })
        .catch(() => {
            if (responseIsStale()) return { groups: [] };
            flagSummaryData = null;
            flagSummaryConfigKey = null;
            selectedFlagFilter = null;
            _clearFlagLabelIndex();
            container.innerHTML = '<div class="run-list-empty" style="color: #f88;">Error loading</div>';
            updateRunSelect();
            return { groups: [] };
        });
}

// Highlight the selected flag in the filter list
function _updateFlagFilterSelection() {
    const container = document.getElementById('flag-filter-list');
    if (!container) return;
    container.querySelectorAll('.run-list-item').forEach(el => el.classList.remove('selected'));
    // "All" is first child
    if (selectedFlagFilter === null) {
        const first = container.querySelector('.run-list-item');
        if (first) first.classList.add('selected');
    } else {
        container.querySelectorAll('.run-list-item').forEach(el => {
            // Check the text of the first span child (label), not the full textContent (which includes stats)
            const labelSpan = el.querySelector('span');
            const labelText = labelSpan ? labelSpan.textContent : el.textContent;
            if (labelText === selectedFlagFilter) el.classList.add('selected');
        });
    }
    // Update stats label next to "Select Run:"
    _updateFlagFilterStats();
}

// Show mean ± std and running time below "Delete This Run" for the selected flag
function _filterRunsByArg(runs) {
    const argMatchIds = _getArgFilterMatchingRunIds();
    if (!argMatchIds) return runs;
    return runs.filter(r => argMatchIds.has(r.run_id));
}

function _updateFlagFilterStats() {
    const statsEl = document.getElementById('flag-filter-stats');
    if (!statsEl) return;
    if (!flagSummaryData || !flagSummaryData.groups) {
        statsEl.style.display = 'none';
        statsEl.textContent = '';
        return;
    }

    let html = '';
    if (selectedFlagFilter === null) {
        // "All" selected: aggregate across all groups
        const allRuns = flagSummaryData.groups.flatMap(g => g.runs || []);
        const filtered = _filterRunsByArg(allRuns);
        if (filtered.length > 0) {
            html = _computeGroupStats('All runs', filtered, { completedLabel: 'All runs (completed)' });
        }
    } else {
        const group = flagSummaryData.groups.find(g => g.label === selectedFlagFilter);
        if (!group) { statsEl.style.display = 'none'; return; }
        const filtered = _filterRunsByArg(group.runs || []);
        html = _computeGroupStats(group.label, filtered);
    }

    if (html) {
        statsEl.style.display = 'block';
        statsEl.innerHTML = html;
    } else {
        statsEl.style.display = 'none';
    }
}

// ─── Arg-based filter ───────────────────────────────────────────────

function _setArgFilterUIMessage(message) {
    const container = document.getElementById('arg-filter-controls');
    if (!container) return;
    container.innerHTML = `<div class="run-list-empty">${message}</div>`;
}

function getArgFiltersForRun(runId) {
    if (!runId || !argFilterData || !Array.isArray(argFilterData.runs)) {
        return null;
    }
    const match = argFilterData.runs.find(run => run && run.run_id === runId);
    return normalizeArgFilterMap(match ? match.args : null);
}

function _syncSelectedArgFilters(
    keys,
    keyValues,
    keyDefaults = {},
    persistedFilters = null,
    preferredFilters = null
) {
    const nextFilters = {};
    keys.forEach((key) => {
        const values = keyValues[key] || [];
        const defaultValue = Object.prototype.hasOwnProperty.call(keyDefaults, key)
            ? keyDefaults[key]
            : '';
        const hasPreferredValue = preferredFilters && Object.prototype.hasOwnProperty.call(preferredFilters, key);
        let selectedValue = defaultValue;
        if (hasPreferredValue) {
            selectedValue = preferredFilters[key];
        } else if (persistedFilters && Object.prototype.hasOwnProperty.call(persistedFilters, key)) {
            selectedValue = persistedFilters[key];
        } else if (Object.prototype.hasOwnProperty.call(selectedArgFilters, key)) {
            selectedValue = selectedArgFilters[key];
        }
        if (selectedValue === '') {
            nextFilters[key] = '';
            return;
        }
        if (hasPreferredValue) {
            nextFilters[key] = selectedValue;
            return;
        }
        nextFilters[key] = values.includes(selectedValue)
            ? selectedValue
            : (values.includes(defaultValue) ? defaultValue : '');
    });
    selectedArgFilters = nextFilters;
}

function fetchRunArgs(options = {}) {
    const config = options.config || getActiveConfigurationSelection();
    const requestConfigKey = getConfigKey(config);
    if (!isConfigComplete(config)) {
        argFilterData = null;
        argFilterConfigKey = null;
        _resetArgFilterUI('Select a configuration first...');
        return Promise.resolve({});
    }
    const params = new URLSearchParams();
    params.set('action_space', config.action_space);
    params.set('observation_type', config.observation_type);
    params.set('model_name', config.model_name);

    return fetch(`/api/run-args?${params.toString()}`)
        .then(r => r.json())
        .then(data => {
            if (requestConfigKey !== getConfigKey(getActiveConfigurationSelection())) return data;
            const previousSummaryRunIds = new Set(getFastRunSummaryRunIds());
            argFilterData = data;
            argFilterConfigKey = requestConfigKey;
            updateSidebarDataCache(requestConfigKey, { runArgs: data });
            _populateArgFilterControls(data, requestConfigKey);
            _updateFlagFilterGraying();
            const previousRunId = currentRunId;
            const selectionChanged = updateRunSelect();
            if (selectionChanged && currentRunId && currentRunId !== previousRunId) {
                changeRun();
            }
            const nextSummaryRunIds = new Set(getFastRunSummaryRunIds());
            const summaryRunIdsChanged = (
                previousSummaryRunIds.size !== nextSummaryRunIds.size ||
                [...previousSummaryRunIds].some(runId => !nextSummaryRunIds.has(runId))
            );
            if (summaryRunIdsChanged) refreshVisibleRunSummaries();
            return data;
        })
        .catch(() => {
            argFilterData = null;
            argFilterConfigKey = null;
            _resetArgFilterUI('Failed to load arg filters.');
            return {};
        });
}

function _resetArgFilterUI(message = 'No arg filters configured.') {
    selectedArgFilters = {};
    _setArgFilterUIMessage(message);
}

function _populateArgFilterControls(data, configKey = argFilterConfigKey) {
    const container = document.getElementById('arg-filter-controls');
    if (!container) return;
    const keys = data.keys || [];
    const keyValues = data.key_values || {};
    const keyDefaults = data.key_defaults || {};
    const preferredFilters = pendingArgFilterSelection;
    pendingArgFilterSelection = null;
    const persistedFilters = preferredFilters ? null : _loadPersistedArgFilters(configKey);

    _syncSelectedArgFilters(keys, keyValues, keyDefaults, persistedFilters, preferredFilters);

    if (keys.length === 0) {
        _setArgFilterUIMessage('No arg filters configured.');
        return;
    }

    container.innerHTML = '';
    keys.forEach((key) => {
        const row = document.createElement('div');
        row.style.display = 'flex';
        row.style.alignItems = 'center';
        row.style.gap = '4px';

        const label = document.createElement('div');
        label.textContent = key;
        label.style.flex = '0 0 110px';
        label.style.fontSize = '0.8em';
        label.style.color = '#bbb';
        label.style.overflow = 'hidden';
        label.style.textOverflow = 'ellipsis';
        label.style.whiteSpace = 'nowrap';
        label.title = key;
        row.appendChild(label);

        const select = document.createElement('select');
        select.dataset.argFilterKey = key;
        select.style.flex = '1';
        select.style.padding = '4px 6px';
        select.style.background = '#1e1e1e';
        select.style.color = '#eee';
        select.style.border = '1px solid #444';
        select.style.borderRadius = '4px';
        select.style.fontSize = '0.82em';

        const allOption = document.createElement('option');
        allOption.value = '';
        allOption.textContent = '(all)';
        select.appendChild(allOption);

        const optionValues = [...(keyValues[key] || [])];
        const selectedValue = selectedArgFilters[key] || '';
        if (selectedValue && !optionValues.includes(selectedValue)) {
            optionValues.push(selectedValue);
        }

        optionValues.forEach((value) => {
            const opt = document.createElement('option');
            opt.value = value;
            opt.textContent = value;
            if (value === selectedValue) opt.selected = true;
            select.appendChild(opt);
        });
        select.value = selectedValue;

        select.disabled = optionValues.length === 0;
        select.addEventListener('change', () => {
            selectedArgFilters[key] = select.value;
            _persistSelectedArgFilters(configKey);
            _updateFlagFilterGraying();
            const previousRunId = currentRunId;
            const selectionChanged = updateRunSelect();
            if (selectionChanged && currentRunId && currentRunId !== previousRunId) {
                changeRun();
            }
            fetchFlagSummary();
            refreshVisibleRunSummaries();
        });

        row.appendChild(select);
        container.appendChild(row);
    });
}

// Returns set of run_ids that match the arg filter, or null if no filter active
function _getArgFilterMatchingRunIds() {
    if (!argFilterData || !argFilterData.runs) return null;
    const activeFilters = Object.entries(selectedArgFilters).filter(([, value]) => value);
    if (activeFilters.length === 0) return null;
    const matching = new Set();
    for (const r of argFilterData.runs) {
        const matchesAll = activeFilters.every(([key, value]) => {
            const runValue = r.args ? r.args[key] : undefined;
            // Runs that predate a filter key (missing from args) are not excluded
            if (runValue === undefined) return true;
            return _normalizeArgFilterValue(runValue) === value;
        });
        if (matchesAll) matching.add(r.run_id);
    }
    return matching;
}

// Gray out flag labels that have no runs matching the arg filter
function _updateFlagFilterGraying() {
    const container = document.getElementById('flag-filter-list');
    if (!container) return;
    const matchingIds = _getArgFilterMatchingRunIds();
    if (!matchingIds) {
        // No arg filter — remove all graying
        container.querySelectorAll('.run-list-item').forEach(el => {
            el.style.opacity = '';
            el.style.pointerEvents = '';
        });
        return;
    }
    // Need flag-to-runs mapping from flagSummaryData
    container.querySelectorAll('.run-list-item').forEach(el => {
        const labelSpan = el.querySelector('span');
        const labelText = labelSpan ? labelSpan.textContent : el.textContent;
        if (labelText === 'All') {
            el.style.opacity = '';
            el.style.pointerEvents = '';
            return;
        }
        // Find the group for this label
        const group = flagSummaryData && flagSummaryData.groups
            ? flagSummaryData.groups.find(g => g.label === labelText)
            : null;
        if (!group || !group.runs) {
            // Flag summary not loaded yet — don't gray out prematurely
            el.style.opacity = '';
            el.style.pointerEvents = '';
            return;
        }
        const hasMatch = group.runs.some(r => matchingIds.has(r.run_id));
        // Dimmed, still clickable: a click clears the arg filters that hide it.
        el.style.opacity = hasMatch ? '' : '0.3';
        el.style.pointerEvents = '';
    });
}

// Clicking a flag group overrides saved arg filters that hide all its runs,
// e.g. vanilla_policy_judge=False kept from a P+J run hides every
// no-tutorial rwom run. Strict like the run list: a run without the key fails.
function _runMatchesArgFilter(run, key, value) {
    const runValue = run.args ? run.args[key] : undefined;
    return runValue !== undefined && _normalizeArgFilterValue(runValue) === value;
}

function _clearArgFiltersHidingGroup(label) {
    if (!argFilterData || !Array.isArray(argFilterData.runs)) return;
    if (argFilterConfigKey !== getConfigKey(getActiveConfigurationSelection())) return;
    const groupRuns = argFilterData.runs.filter(r => r && flagLabelByRunId.get(r.run_id) === label);
    const active = Object.entries(selectedArgFilters).filter(([, value]) => value);
    if (groupRuns.length === 0 || active.length === 0) return;
    if (groupRuns.some(r => active.every(([key, value]) => _runMatchesArgFilter(r, key, value)))) return;
    active.forEach(([key, value]) => {
        if (!groupRuns.some(r => _runMatchesArgFilter(r, key, value))) selectedArgFilters[key] = '';
    });
    // Filters that only hide the group together: clear them all.
    if (!groupRuns.some(r => Object.entries(selectedArgFilters)
        .every(([key, value]) => !value || _runMatchesArgFilter(r, key, value)))) {
        active.forEach(([key]) => { selectedArgFilters[key] = ''; });
    }
    _persistSelectedArgFilters(argFilterConfigKey);
    _populateArgFilterControls(argFilterData, argFilterConfigKey);
    _updateFlagFilterGraying();
}
