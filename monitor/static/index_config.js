function initDatasetSelector() {
    const list = document.getElementById('dataset-selector-list');
    if (!list) return;
    const items = Array.from(list.querySelectorAll('[data-dataset]'));
    const datasetValues = items.map(item => item.dataset.dataset).filter(Boolean);
    if (!datasetValues.includes(currentDataset)) {
        currentDataset = datasetValues[0] || 'OSWorld';
    }

    const updateSelection = () => {
        items.forEach(item => {
            item.classList.toggle('selected', item.dataset.dataset === currentDataset);
        });
    };

    items.forEach(item => {
        item.addEventListener('click', () => {
            const next = item.dataset.dataset || 'OSWorld';
            if (next === currentDataset) {
                updateSelection();
                return;
            }
            currentDataset = next;
            updateSelection();
            try { localStorage.setItem('selectedDataset', next); } catch (e) {}
            // The selected config/run belong to the previous dataset — drop them
            // from the URL so reload resolves a config in the new dataset.
            try {
                const url = new URL(window.location.href);
                url.searchParams.set('dataset', next);
                ['action_space', 'observation_type', 'model_name', 'run_id', 'active_host'].forEach(k => url.searchParams.delete(k));
                window.history.replaceState({}, '', url);
            } catch (e) {}
            window.location.reload();
        });
    });

    updateSelection();
}

// Switch dataset without a page reload and drop client state from the old one.
// Responses still in flight for the old dataset are dropped by the fetch patch.
// The caller then selects a config/run in the new dataset.
function switchDatasetInPage(nextDataset) {
    currentDataset = nextDataset || 'OSWorld';
    datasetGeneration++;
    try { localStorage.setItem('selectedDataset', currentDataset); } catch (e) {}
    document.querySelectorAll('#dataset-selector-list [data-dataset]').forEach(item => {
        item.classList.toggle('selected', item.dataset.dataset === currentDataset);
    });
    try {
        const url = new URL(window.location.href);
        url.searchParams.set('dataset', currentDataset);
        window.history.replaceState({}, '', url);
    } catch (e) {}

    sidebarDataCache.clear();
    activeRunSidebarRefreshInFlight.clear();
    availableRunCountResponseSeq = new Map();
    availableConfigs = [];
    currentConfig = null;
    allTaskData = null;
    window.__latestTaskData = null;
    categoryStats = {};
    // Old task cards would open tasks of the old dataset under the new one.
    const taskContainer = document.getElementById('task-container');
    if (taskContainer) {
        taskContainer.innerHTML = '<div class="loading-spinner"><div class="spinner"></div><div>Loading task data...</div></div>';
    }

    // A best-run lookup from the old dataset is dropped and never restores its button.
    const bestRunBtn = document.getElementById('best-run-btn');
    if (bestRunBtn && bestRunBtn.disabled && bestRunBtn.dataset.idleHtml) {
        bestRunBtn.disabled = false;
        bestRunBtn.innerHTML = bestRunBtn.dataset.idleHtml;
    }
}
let selectedFlagFilter = null;   // null = "All", or a flag label string
let flagSummaryData = null;      // cached /api/flag-summary response
let flagSummaryConfigKey = null;
let flagLabelByRunId = new Map();
let argFilterData = null;          // cached /api/run-args response
let argFilterConfigKey = null;
let selectedArgFilters = {};       // key -> selected value, '' = all values
let pendingArgFilterSelection = null;
let scheduledRunSelectUpdate = null;
const ARG_FILTER_STORAGE_PREFIX = 'osworld_arg_filters::';
let configSelectionGeneration = 0;
const RUN_LIST_FAST_SUMMARY_LIMIT = 8;
const RUN_LIST_TARGETED_SUMMARY_LIMIT = 32;
let preferMostRecentRunOnNextSelection = false;
let pendingAutoChangeRun = false;
let categoryStats = {};
const activeRunSidebarRefreshInFlight = new Set();

function getActiveRunConfigCount(config) {
    if (!isConfigComplete(config)) return 1;
    const runIds = new Set();
    for (const run of activeRuns) {
        if (configsMatch(run, config) && run && run.run_id) {
            runIds.add(run.run_id);
        }
    }
    return Math.max(runIds.size, 1);
}

function isSelectedActiveRunRequest(runId, config = null) {
    if (!runId || !selectedActiveRunKey) return false;
    const selectionConfig = config || getActiveConfigurationSelection();
    if (getActiveRunKey({ ...selectionConfig, run_id: runId }) === selectedActiveRunKey) {
        return true;
    }
    return !!getSelectedActiveRunCandidate(runId, selectionConfig);
}

function getSelectedActiveRunCandidate(runId, config = null) {
    if (!runId || !selectedActiveRunKey || !Array.isArray(activeRuns)) return null;
    const selectionConfig = config || getActiveConfigurationSelection();
    if (!isConfigComplete(selectionConfig)) return null;
    return activeRuns.find(run =>
        run &&
        run.run_id === runId &&
        configsMatch(run, selectionConfig) &&
        getActiveRunKey(run) === selectedActiveRunKey
    ) || null;
}

function getRunSelectionActiveKey(runId, config = null) {
    const selectionConfig = config || getActiveConfigurationSelection();
    const selectedActiveRun = getSelectedActiveRunCandidate(runId, selectionConfig);
    if (selectedActiveRun) return getActiveRunKey(selectedActiveRun);
    return getActiveRunKey({
        ...selectionConfig,
        run_id: runId,
        active_host: selectionConfig?.run_id === runId ? getActiveRunHost(selectionConfig) : '',
    });
}

function waitForFastSidebarBeforeHeavy(promise, timeoutMs = 500) {
    return Promise.race([
        Promise.resolve(promise),
        new Promise(resolve => setTimeout(resolve, timeoutMs)),
    ]);
}

function updateSidebarDataCache(configKey, patch) {
    if (!configKey) return;
    sidebarDataCache.set(configKey, {
        ...(sidebarDataCache.get(configKey) || {}),
        ...patch,
    });
}

function _runCollectionHasRun(collection, runId) {
    return Array.isArray(collection) && collection.some(run => run && run.run_id === runId);
}

function _flagSummaryHasRun(runId) {
    const groups = flagSummaryData && Array.isArray(flagSummaryData.groups)
        ? flagSummaryData.groups
        : [];
    return groups.some(group => _runCollectionHasRun(group && group.runs, runId));
}

function activeRunSidebarDataNeedsRefresh(run) {
    const configKey = getConfigKey(run);
    if (!configKey || !run || !run.run_id) return false;

    if (availableRunsConfigKey !== configKey || !_runCollectionHasRun(availableRuns, run.run_id)) {
        return true;
    }
    if (argFilterConfigKey !== configKey || !argFilterData || !_runCollectionHasRun(argFilterData.runs, run.run_id)) {
        return true;
    }

    const expectedFlag = typeof run.flag_label === 'string' && run.flag_label
        ? run.flag_label
        : null;
    if (
        expectedFlag &&
        (!(flagLabelByRunId instanceof Map) || flagLabelByRunId.get(run.run_id) !== expectedFlag)
    ) {
        return true;
    }

    if (
        flagSummaryConfigKey === configKey &&
        flagSummaryData &&
        Array.isArray(flagSummaryData.groups) &&
        !_flagSummaryHasRun(run.run_id)
    ) {
        return true;
    }

    return false;
}

function invalidateFlagSummaryForActiveRun(run) {
    const configKey = getConfigKey(run);
    if (
        !configKey ||
        flagSummaryConfigKey !== configKey ||
        !flagSummaryData ||
        _flagSummaryHasRun(run.run_id)
    ) {
        return;
    }

    flagSummaryData = null;
    flagSummaryConfigKey = null;

    const cached = sidebarDataCache.get(configKey);
    if (!cached || !Object.prototype.hasOwnProperty.call(cached, 'flagSummary')) return;
    const nextCached = { ...cached };
    delete nextCached.flagSummary;
    sidebarDataCache.set(configKey, nextCached);
}

function refreshSidebarDataForActiveRun(run, options = {}) {
    if (!run || !run.run_id) return Promise.resolve(false);
    const config = {
        action_space: run.action_space,
        observation_type: run.observation_type,
        model_name: run.model_name,
        run_id: run.run_id,
    };
    const configKey = getConfigKey(config);
    if (!configKey) return Promise.resolve(false);

    const forceRefresh = options.forceRefresh === true;
    if (!forceRefresh && !activeRunSidebarDataNeedsRefresh(run)) {
        return Promise.resolve(false);
    }

    invalidateFlagSummaryForActiveRun(run);

    const refreshKey = `${configKey}::${run.run_id}`;
    if (activeRunSidebarRefreshInFlight.has(refreshKey)) {
        return Promise.resolve(false);
    }
    activeRunSidebarRefreshInFlight.add(refreshKey);

    return Promise.allSettled([
        fetchFlagLabels({ config }),
        fetchRunArgs({ config }),
        fetchAvailableRuns({
            config,
            forceRefresh: true,
            summaryRunIds: [run.run_id],
        }),
    ])
        .then(() => fetchFlagSummary({ config }).catch(() => ({ groups: [] })))
        .then(() => true)
        .catch(error => {
            console.error('Error refreshing active run sidebar data:', error);
            return false;
        })
        .finally(() => {
            activeRunSidebarRefreshInFlight.delete(refreshKey);
        });
}

function refreshSelectedActiveRunSidebarData(options = {}) {
    const config = getActiveConfigurationSelection();
    if (!isConfigComplete(config) || !currentRunId || !Array.isArray(activeRuns)) {
        return Promise.resolve(false);
    }

    const selectedRun = activeRuns.find(run => {
        if (!run || run.run_id !== currentRunId || !configsMatch(run, config)) return false;
        return !selectedActiveRunKey || getActiveRunKey(run) === selectedActiveRunKey;
    });
    if (!selectedRun) return Promise.resolve(false);

    return refreshSidebarDataForActiveRun(selectedRun, options);
}

function applyCachedSidebarData(config) {
    const configKey = getConfigKey(config);
    const cached = configKey ? sidebarDataCache.get(configKey) : null;
    if (!cached) return false;

    let applied = false;
    if (Array.isArray(cached.runs)) {
        availableRuns = cached.runs;
        availableRunsConfigKey = configKey;
        applied = true;
    }
    if (cached.runArgs) {
        argFilterData = cached.runArgs;
        argFilterConfigKey = configKey;
        _populateArgFilterControls(cached.runArgs, configKey);
        applied = true;
    }
    if (cached.flagSummary) {
        flagSummaryData = cached.flagSummary;
        flagSummaryConfigKey = configKey;
        _indexFlagLabelGroups(cached.flagSummary.groups || []);
        _renderFlagFilterList(cached.flagSummary.groups || []);
        applied = true;
    } else if (Array.isArray(cached.flagLabels)) {
        _indexFlagLabelGroups(cached.flagLabels);
        _renderFlagFilterList(cached.flagLabels);
        applied = true;
    }
    if (applied) {
        updateRunSelect();
        syncCurrentConfigRunStateFromAvailableRuns();
        _updateFlagFilterGraying();
    }
    return applied;
}

function _getArgFilterStorageKey(configKey) {
    return configKey ? `${ARG_FILTER_STORAGE_PREFIX}${configKey}` : null;
}

function _loadPersistedArgFilters(configKey) {
    const storageKey = _getArgFilterStorageKey(configKey);
    if (!storageKey) return null;
    try {
        const raw = window.localStorage.getItem(storageKey);
        if (!raw) return null;
        const parsed = JSON.parse(raw);
        return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : null;
    } catch (_) {
        return null;
    }
}

function _persistSelectedArgFilters(configKey = argFilterConfigKey) {
    const storageKey = _getArgFilterStorageKey(configKey);
    if (!storageKey) return;
    try {
        window.localStorage.setItem(storageKey, JSON.stringify(selectedArgFilters || {}));
    } catch (_) {
        // Ignore storage errors; filters will still work for the current session.
    }
}

function maybeCommitPendingAutoRunChange(selectionChanged, previousRunId = null) {
    if (!pendingAutoChangeRun || !currentRunId) return;
    pendingAutoChangeRun = false;
    if (!selectionChanged) return;
    if (previousRunId !== null && currentRunId === previousRunId) return;
    changeRun();
}

function scheduleRunSelectUpdate() {
    if (scheduledRunSelectUpdate !== null) {
        clearTimeout(scheduledRunSelectUpdate);
    }
    scheduledRunSelectUpdate = setTimeout(() => {
        scheduledRunSelectUpdate = null;
        updateRunSelect();
    }, 75);
}

function _clearFlagLabelIndex() {
    flagLabelByRunId = new Map();
}

function _indexFlagLabelGroups(groups) {
    const nextIndex = new Map();
    (groups || []).forEach(group => {
        const label = typeof group?.label === 'string' ? group.label : null;
        if (!label) return;

        if (Array.isArray(group.run_ids)) {
            group.run_ids.forEach(runId => {
                if (typeof runId === 'string' && runId) {
                    nextIndex.set(runId, label);
                }
            });
        }

        if (Array.isArray(group.runs)) {
            group.runs.forEach(run => {
                const runId = typeof run?.run_id === 'string' ? run.run_id : null;
                if (runId) {
                    nextIndex.set(runId, label);
                }
            });
        }
    });
    flagLabelByRunId = nextIndex;
}

function getFlagLabelForRun(runId) {
    if (!runId) return null;
    return flagLabelByRunId.get(runId) || null;
}

function getConfigListElement() {
    return document.getElementById('config-selector-list');
}

function getConfigIndex(config) {
    if (!config) return -1;
    return availableConfigs.findIndex((candidate) => configsMatch(candidate, config));
}

function getSelectedConfigIndex() {
    const list = getConfigListElement();
    if (!list) return -1;
    const selected = list.querySelector('.config-list-item.selected');
    if (!selected) return -1;
    const index = Number.parseInt(selected.dataset.configIndex || '', 10);
    return Number.isNaN(index) ? -1 : index;
}

function getSelectedConfigFromList() {
    const selectedIndex = getSelectedConfigIndex();
    if (selectedIndex < 0 || selectedIndex >= availableConfigs.length) return null;
    return availableConfigs[selectedIndex];
}

function getActiveConfigurationSelection() {
    const urlConfig = getConfigFromURL();
    if (isConfigComplete(urlConfig)) return urlConfig;
    return getSelectedConfigFromList() || availableConfigs[0] || null;
}

function selectConfigInList(index) {
    const list = getConfigListElement();
    if (!list) return;

    const previous = list.querySelector('.config-list-item.selected');
    if (previous) previous.classList.remove('selected');

    if (index < 0 || index >= availableConfigs.length) return;

    const target = list.querySelector(`.config-list-item[data-config-index="${index}"]`);
    if (!target) return;

    target.classList.add('selected');
}

// When true, the stat-card labeled "Wrong data" is repurposed as "MISMATCH"
// for GT-rollout runs: count = State0/State1-mismatched tasks, click = filter to
// state1_mismatch, sub-buttons (Tutorial / Evaluation) are hidden.
let GT_ROLLOUT_MISMATCH_MODE = false;

function applyGtRolloutMismatchMode(enabled) {
    const wasEnabled = GT_ROLLOUT_MISMATCH_MODE;
    GT_ROLLOUT_MISMATCH_MODE = !!enabled;
    const card = document.getElementById('wrong-data-stat-card');
    if (!card) return;
    const labelEl = document.getElementById('wrong-data-stat-label');
    const subButtons = document.getElementById('wrong-data-filter-buttons');
    if (GT_ROLLOUT_MISMATCH_MODE) {
        if (labelEl) labelEl.textContent = card.getAttribute('data-mismatch-label') || 'MISMATCH';
        const t = card.getAttribute('data-mismatch-title');
        if (t) card.setAttribute('title', t);
        if (subButtons) subButtons.style.display = 'none';
    } else {
        if (labelEl) labelEl.textContent = card.getAttribute('data-default-label') || 'Wrong data';
        const t = card.getAttribute('data-default-title');
        if (t) card.setAttribute('title', t);
        if (subButtons) subButtons.style.display = '';
    }
    // If mode changed, user may be on a filter that's no longer applicable — re-render count.
    if (wasEnabled !== GT_ROLLOUT_MISMATCH_MODE && typeof window.__latestTaskData !== 'undefined' && window.__latestTaskData) {
        try { updateStatistics(window.__latestTaskData); } catch (_) {}
    }
}

// Get configuration from URL parameters
function getConfigFromURL() {
    const urlParams = new URLSearchParams(window.location.search);
    const noGdrive = urlParams.get('no_googledrive');
    return {
        action_space: urlParams.get('action_space'),
        observation_type: urlParams.get('observation_type'),
        model_name: urlParams.get('model_name'),
        run_id: urlParams.get('run_id'),
        active_host: urlParams.get('active_host'),
        // Default to true (hide GDrive) when param is absent
        no_googledrive: noGdrive === null ? true : (noGdrive === '1' || noGdrive === 'true' || noGdrive === 'yes')
    };
}

function getPersistedLastConfig() {
    try {
        const raw = window.localStorage.getItem(getLastConfigStorageKey());
        if (!raw) return null;
        const parsed = JSON.parse(raw);
        if (!isConfigComplete(parsed)) return null;
        return {
            action_space: parsed.action_space,
            observation_type: parsed.observation_type,
            model_name: parsed.model_name,
            run_id: parsed.run_id || null,
            no_googledrive: parsed.no_googledrive !== false,
        };
    } catch (error) {
        return null;
    }
}

function persistLastConfig(config) {
    if (!isConfigComplete(config)) return;
    try {
        window.localStorage.setItem(getLastConfigStorageKey(), JSON.stringify({
            action_space: config.action_space,
            observation_type: config.observation_type,
            model_name: config.model_name,
            run_id: config.run_id || null,
            no_googledrive: config.no_googledrive !== false,
        }));
    } catch (error) {
        // localStorage may be unavailable; ignore and use server-side hints.
    }
}

// Update URL parameters with current configuration
function updateURLWithConfig(config, options = {}) {
    const url = new URL(window.location);
    const previous = getConfigFromURL();
    const sameRun = configsMatch(previous, config) && previous.run_id === config.run_id;
    const activeHost = options.activeHost ?? (sameRun ? getActiveRunHost(config) : '');
    if (config.action_space) url.searchParams.set('action_space', config.action_space);
    else url.searchParams.delete('action_space');
    if (config.observation_type) url.searchParams.set('observation_type', config.observation_type);
    else url.searchParams.delete('observation_type');
    if (config.model_name) url.searchParams.set('model_name', config.model_name);
    else url.searchParams.delete('model_name');
    if (config.run_id) url.searchParams.set('run_id', config.run_id);
    else url.searchParams.delete('run_id');
    if (activeHost) url.searchParams.set('active_host', activeHost);
    else url.searchParams.delete('active_host');
    if (config.no_googledrive === false) url.searchParams.set('no_googledrive', '0');
    else url.searchParams.delete('no_googledrive');

    window.history.replaceState({}, '', url);
    persistLastConfig(config);

    const noGdriveCheckbox = document.getElementById('no-googledrive-checkbox');
    if (noGdriveCheckbox) noGdriveCheckbox.checked = config.no_googledrive !== false;
}

function isStaleConfigResponse(requestGeneration, requestConfigKey) {
    if (requestGeneration !== null && requestGeneration !== configSelectionGeneration) {
        return true;
    }
    return !!requestConfigKey && requestConfigKey !== getConfigKey(getActiveConfigurationSelection());
}

function isStaleCurrentConfigResponse(requestSeq, requestConfig) {
    if (requestSeq !== configFetchRequestSeq) return true;
    const activeUrlConfig = getConfigFromURL();
    if (!isConfigComplete(activeUrlConfig)) return false;
    if (!configsMatch(requestConfig, activeUrlConfig)) return true;
    const activeRunId = activeUrlConfig.run_id || currentRunId || null;
    return !!(requestConfig.run_id && activeRunId && requestConfig.run_id !== activeRunId);
}

function getTaskFetchRequestConfig() {
    const requestConfig = getConfigFromURL();
    if (!requestConfig.run_id && currentRunId) {
        requestConfig.run_id = currentRunId;
    }
    return requestConfig;
}

function isStaleTaskResponse(requestSeq, requestConfig) {
    if (requestSeq !== tasksFetchRequestSeq) return true;
    const activeUrlConfig = getConfigFromURL();
    if (!isConfigComplete(activeUrlConfig)) return false;
    if (!configsMatch(requestConfig, activeUrlConfig)) return true;
    const requestRunId = requestConfig.run_id || null;
    const activeRunId = activeUrlConfig.run_id || currentRunId || null;
    return !!(requestRunId && activeRunId && requestRunId !== activeRunId);
}

// Switch to the config under which the current run actually exists (when suggested by API)
function fetchConfigSwitchSidebarData(config, requestGeneration, maybeApplySelectedRun) {
    fetchFlagLabels({ config, generation: requestGeneration });
    fetchRunArgs({ config });

    const runsPromise = fetchAvailableRuns({
        config,
        generation: requestGeneration,
        forceRefresh: true,
    })
        .then(data => {
            maybeApplySelectedRun();
            return data;
        });

    waitForFastSidebarBeforeHeavy(runsPromise)
        .finally(() => {
            // A newer selection (or dataset switch) owns the flag summary now.
            if (requestGeneration !== configSelectionGeneration) return;
            fetchFlagSummary({ config, generation: requestGeneration })
                .then(data => {
                    maybeApplySelectedRun();
                    _updateFlagFilterGraying();
                    return data;
                });
        });

    return runsPromise;
}

function resetConfigSelectionSidebar(selectedFlag = null, selectedArgFiltersOverride = null) {
    flagSummaryData = null;
    flagSummaryConfigKey = null;
    selectedFlagFilter = selectedFlag;
    _clearFlagLabelIndex();
    argFilterData = null;
    argFilterConfigKey = null;
    pendingArgFilterSelection = normalizeArgFilterMap(selectedArgFiltersOverride);
    _resetArgFilterUI('Loading...');
    _resetAggregateSinceResumeDefault();
    availableRuns = [];
    availableRunsConfigKey = null;
    preferMostRecentRunOnNextSelection = false;
    pendingAutoChangeRun = false;

    const flagContainer = document.getElementById('flag-filter-list');
    if (flagContainer) flagContainer.innerHTML = '<div class="run-list-empty">Loading flags...</div>';
    updateRunSelect();
}

function refreshConfigSelectionData(config, onFallback = null) {
    const requestGeneration = ++configSelectionGeneration;
    let appliedRunId = null;
    const maybeApplySelectedRun = () => {
        if (requestGeneration !== configSelectionGeneration) return;
        if (!currentRunId || currentRunId === appliedRunId) return;
        appliedRunId = currentRunId;
        changeRun();
    };

    if (applyCachedSidebarData(config)) {
        maybeApplySelectedRun();
    }

    return fetchConfigSwitchSidebarData(config, requestGeneration, maybeApplySelectedRun)
        .finally(() => {
            if (requestGeneration !== configSelectionGeneration) return;
            if (appliedRunId) return;
            fetchConfig();
            fetchTasks({ forceRefresh: true });
            fetchRunningTime({ forceRefresh: true });
            if (typeof onFallback === 'function') onFallback();
        });
}

function switchToSuggestedConfig() {
    const btn = document.getElementById('switch-config-btn');
    const suggestedModel = btn && btn.dataset.suggestedModel;
    if (!suggestedModel) return;
    const urlConfig = getConfigFromURL();
    let actionSpace = urlConfig.action_space;
    let observationType = urlConfig.observation_type;
    if (!actionSpace || !observationType) {
        const match = availableConfigs.find((c) => c.model_name === suggestedModel);
        if (match) {
            actionSpace = match.action_space;
            observationType = match.observation_type;
        } else if (availableConfigs.length > 0) {
            actionSpace = availableConfigs[0].action_space;
            observationType = availableConfigs[0].observation_type;
        }
    }
    const newConfig = {
        action_space: actionSpace,
        observation_type: observationType,
        model_name: suggestedModel,
        run_id: urlConfig.run_id || currentRunId,
    };
    if (!newConfig.action_space || !newConfig.observation_type) return;
    updateURLWithConfig(newConfig);
    currentRunId = newConfig.run_id || null;
    const idx = availableConfigs.findIndex(
        (c) =>
            c.action_space === newConfig.action_space &&
            c.observation_type === newConfig.observation_type &&
            c.model_name === suggestedModel
    );
    if (idx >= 0) selectConfigInList(idx);
    document.getElementById('switch-config-hint').style.display = 'none';
    resetConfigSelectionSidebar();
    refreshConfigSelectionData(newConfig);
}

// Build API URL with config parameters
function buildAPIURL(endpoint, config = null) {
    const params = new URLSearchParams();
    const configToUse = config || getConfigFromURL();

    if (configToUse.action_space) params.set('action_space', configToUse.action_space);
    if (configToUse.observation_type) params.set('observation_type', configToUse.observation_type);
    if (configToUse.model_name) params.set('model_name', configToUse.model_name);
    if (configToUse.run_id || currentRunId) params.set('run_id', configToUse.run_id || currentRunId);
    if (configToUse.no_googledrive === false) params.set('no_googledrive', '0');

    return params.toString() ? `${endpoint}?${params.toString()}` : endpoint;
}

function fetchFastSidebarData(options = {}) {
    const config = options.config || getActiveConfigurationSelection();
    if (!isConfigComplete(config)) return Promise.resolve([]);

    const fetchRuns = () => fetchAvailableRuns({
        config,
        generation: options.generation,
        forceRefresh: options.forceRefresh === true,
        summaryRunIds: options.summaryRunIds || (
            config.run_id ? [config.run_id] : getFastRunSummaryRunIds()
        ),
    });
    const runArgsPromise = fetchRunArgs({ config });
    const runsPromise = runArgsPromise.then(fetchRuns);

    return Promise.allSettled([
        fetchFlagLabels({ config, generation: options.generation }),
        runArgsPromise,
        runsPromise,
    ]);
}

// Fetch available runs for the current configuration
