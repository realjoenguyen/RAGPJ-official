// Update run selector list (replaces old dropdown)
function updateRunSelect() {
    const list = document.getElementById('run-list');
    if (!list) return false;

    const urlConfig = getConfigFromURL();
    const previousRunId = currentRunId;
    const requestedRunId = urlConfig.run_id || currentRunId;

    list.innerHTML = '';

    // Filter runs by selected flag
    const filteredRuns = getFilteredRunsForSelectedFlag();
    _updateFlagFilterStats();

    if (filteredRuns.length === 0) {
        const loadingRuns = isRunListLoading();
        const emptyLabel = loadingRuns ? 'Loading runs...' : 'No runs found';
        if (isSelectedActiveRunRequest(requestedRunId)) {
            currentRunId = requestedRunId;
        } else if (!loadingRuns) {
            preferMostRecentRunOnNextSelection = false;
            pendingAutoChangeRun = false;
            currentRunId = null;
            selectedActiveRunKey = null;
        }
        list.innerHTML = `<div class="run-list-empty">${emptyLabel}</div>`;
        renderActiveRunList();
        return previousRunId !== currentRunId;
    }

    const requestedRunIsSelectedActive = isSelectedActiveRunRequest(requestedRunId);
    const selectedRunId = preferMostRecentRunOnNextSelection
        ? filteredRuns[0].run_id
        : (
            filteredRuns.some(run => run.run_id === requestedRunId)
                ? requestedRunId
                : (requestedRunIsSelectedActive ? requestedRunId : filteredRuns[0].run_id)
        );
    preferMostRecentRunOnNextSelection = false;
    currentRunId = selectedRunId;
    selectedActiveRunKey = getRunSelectionActiveKey(selectedRunId);

    filteredRuns.forEach((run) => {
        const item = document.createElement('div');
        item.className = 'run-list-item';
        item.dataset.runId = run.run_id;

        // Show run_id directly (e.g. 2026_03_29@184405_gpu-node10)
        let displayName = run.run_id;

        // Add running indicator if this run is active
        if (run.is_running) {
            const badge = document.createElement('span');
            badge.className = 'run-running-badge';
            badge.title = 'Running';
            item.appendChild(badge);
        }

        const label = document.createElement('span');
        label.textContent = displayName;
        item.appendChild(label);

        // Show completion counts when summary data is available. Only partial
        // runs get the incomplete styling.
        if (
            typeof run.completed_count === 'number' &&
            typeof run.total_count === 'number' &&
            run.total_count > 0
        ) {
            if (run.completed_count < run.total_count) {
                item.classList.add('run-incomplete');
            }
            const countBadge = document.createElement('span');
            countBadge.className = 'run-count-badge';
            countBadge.textContent = `${run.completed_count}/${run.total_count}`;
            item.appendChild(countBadge);
        }

        if (selectedRunId === run.run_id) {
            item.classList.add('selected');
        }

        item.addEventListener('click', () => {
            selectRunInList(run.run_id, { flagLabel: run.flag_label || null });
            changeRun();
        });

        list.appendChild(item);
    });

    renderActiveRunList();
    return previousRunId !== currentRunId;
}

function moveRunSelection(delta) {
    if (!availableRuns || availableRuns.length === 0) return;

    let idx = availableRuns.findIndex((r) => r.run_id === currentRunId);
    const nextIdx = idx === -1 ? 0 : idx + delta;
    if (nextIdx < 0 || nextIdx >= availableRuns.length || nextIdx === idx) return;

    const targetRun = availableRuns[nextIdx];
    if (!targetRun) return;

    selectRunInList(targetRun.run_id);
    changeRun();
}

// Navigate to the previous run in availableRuns for the current configuration.
function previousRun() {
    moveRunSelection(-1);
}

// Navigate to the next run in availableRuns for the current configuration.
function nextRun() {
    moveRunSelection(1);
}

function maybeSyncFlagFilterToRun(runId, fallbackFlagLabel = null, options = {}) {
    const fallbackLabel = typeof fallbackFlagLabel === 'string' && fallbackFlagLabel
        ? fallbackFlagLabel
        : null;
    const nextFlagLabel = getFlagLabelForRun(runId) || fallbackLabel;
    if (nextFlagLabel === null || nextFlagLabel === selectedFlagFilter) {
        return false;
    }

    currentRunId = runId;
    const config = getConfigFromURL();
    config.run_id = runId;
    updateURLWithConfig(config);

    selectedFlagFilter = nextFlagLabel;
    _updateFlagFilterSelection();
    if (options.updateRunList === false) {
        scheduleRunSelectUpdate();
    } else {
        updateRunSelect();
    }
    return true;
}

function maybeSyncArgFiltersToRun(run, options = {}) {
    if (!run || !run.run_id) return false;
    const nextFilters = getArgFiltersForRun(run.run_id) || normalizeArgFilterMap(run.arg_filters);
    if (!nextFilters) return false;

    pendingArgFilterSelection = nextFilters;
    if (argFilterData && argFilterConfigKey === getConfigKey(getActiveConfigurationSelection())) {
        _populateArgFilterControls(argFilterData, argFilterConfigKey);
        _persistSelectedArgFilters(argFilterConfigKey);
        _updateFlagFilterGraying();
        if (options.updateRunList === false) {
            scheduleRunSelectUpdate();
        } else {
            updateRunSelect();
        }
    } else {
        selectedArgFilters = nextFilters;
    }
    return true;
}

// Helper: select a run in the list by run_id
function selectRunInList(runId, options = {}) {
    const syncFlagFilter = options.syncFlagFilter !== false;
    const shouldScrollIntoView = options.scrollIntoView !== false;
    if (
        syncFlagFilter &&
        maybeSyncFlagFilterToRun(runId, options.flagLabel || null, {
            updateRunList: options.updateRunListOnFilterSync,
        })
    ) {
        return;
    }

    const list = document.getElementById('run-list');
    if (!list) {
        currentRunId = runId;
        return;
    }
    const prev = list.querySelector('.run-list-item.selected');
    if (prev) prev.classList.remove('selected');
    const target = list.querySelector(`.run-list-item[data-run-id="${runId}"]`);
    if (target) {
        target.classList.add('selected');
        if (shouldScrollIntoView) {
            target.scrollIntoView({ block: 'nearest' });
        }
    }
    currentRunId = runId;
    selectedActiveRunKey = getRunSelectionActiveKey(runId);
    renderActiveRunList();
}

// Delete the currently selected run by moving its results into ./trash
async function deleteCurrentConfig() {
    const config = getConfigFromURL();
    if (!config.action_space || !config.observation_type || !config.model_name) {
        alert('No configuration selected.');
        return;
    }
    const configLabel = `${config.action_space} / ${config.observation_type} / ${config.model_name}`;
    const runCount = availableRuns.length;
    if (!window.confirm(`Move ALL ${runCount} run(s) in "${configLabel}" to trash?`)) {
        return;
    }

    const btn = document.getElementById('delete-config-btn');
    const originalHtml = btn ? btn.innerHTML : null;
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Deleting...';
    }

    const generation = datasetGeneration;
    try {
        const params = new URLSearchParams();
        params.set('action_space', config.action_space);
        params.set('observation_type', config.observation_type);
        params.set('model_name', config.model_name);

        const response = await fetch('/api/delete-config', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: params.toString(),
        });
        const data = await response.json();
        if (!response.ok || data.error) {
            throw new Error(data.error || `HTTP ${response.status}`);
        }
        alert(`Moved ${data.moved} run(s) to trash.` + (data.errors.length ? `\nErrors: ${data.errors.join(', ')}` : ''));
        // Dataset switched in-page meanwhile: the UI now shows another dataset.
        if (generation !== datasetGeneration) return;
        // Refresh configs and clear current selection
        availableRuns = [];
        currentRunId = null;
        updateRunSelect();
        fetchAvailableConfigs();
    } catch (err) {
        alert('Failed to delete config: ' + err.message);
    } finally {
        if (btn) {
            btn.disabled = false;
            if (originalHtml) btn.innerHTML = originalHtml;
        }
    }
}

// Run IDs carrying a flag label, from the server: client caches can miss
// runs (summaries skip unscored runs, scoped summaries drop other labels).
async function getRunIdsForFlagFilter(config, label, dataset) {
    const params = new URLSearchParams();
    params.set('dataset', dataset);
    params.set('action_space', config.action_space);
    params.set('observation_type', config.observation_type);
    params.set('model_name', config.model_name);
    const response = await fetch(`/api/flag-labels?${params.toString()}`);
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    const entry = (Array.isArray(data.labels) ? data.labels : []).find(l => l && l.label === label);
    return entry && Array.isArray(entry.run_ids) ? [...entry.run_ids].sort() : [];
}

let flagFilterDeleteInFlight = false;

async function deleteSelectedFlagFilter() {
    // A double click would otherwise run two delete loops over the same runs.
    if (flagFilterDeleteInFlight) return;
    flagFilterDeleteInFlight = true;
    try {
        await _deleteSelectedFlagFilter();
    } finally {
        flagFilterDeleteInFlight = false;
    }
}

async function _deleteSelectedFlagFilter() {
    const label = selectedFlagFilter;
    if (label === null) {
        alert('Select a flag filter first.');
        return;
    }
    const config = getConfigFromURL();
    if (!config.action_space || !config.observation_type || !config.model_name) {
        alert('No configuration selected.');
        return;
    }
    const configKey = getConfigKey(getActiveConfigurationSelection());
    // Pinned: a dataset click mid-loop must not redirect later deletes.
    const dataset = currentDataset || 'OSWorld';
    const generation = datasetGeneration;
    let runIds;
    try {
        runIds = await getRunIdsForFlagFilter(config, label, dataset);
    } catch (err) {
        alert(`Failed to list runs for flag filter "${label}": ${err.message || err}`);
        return;
    }
    if (runIds.length === 0) {
        alert(`No runs found for flag filter "${label}".`);
        return;
    }
    // The delete ignores arg filters, so say which runs the run list hides
    // and which look unfinished (a launching run has no worker markers yet).
    const argMatchIds = argFilterConfigKey === configKey ? _getArgFilterMatchingRunIds() : null;
    const runById = new Map();
    const group = flagSummaryConfigKey === configKey && flagSummaryData && Array.isArray(flagSummaryData.groups)
        ? flagSummaryData.groups.find(g => g.label === label)
        : null;
    (group && Array.isArray(group.runs) ? group.runs : []).forEach(run => run && runById.set(run.run_id, run));
    if (availableRunsConfigKey === configKey && Array.isArray(availableRuns)) {
        availableRuns.forEach(run => {
            if (run && typeof run.completed_count === 'number') runById.set(run.run_id, run);
        });
    }
    const runLines = runIds.map(runId => {
        const run = runById.get(runId);
        const notes = [];
        if (argMatchIds && !argMatchIds.has(runId)) notes.push('hidden by arg filters');
        if (run && typeof run.completed_count === 'number' && typeof run.total_count === 'number' &&
            run.total_count > 0) {
            if (run.completed_count < run.total_count) {
                notes.push(`incomplete ${run.completed_count}/${run.total_count}`);
            }
        } else {
            notes.push('status unknown');
        }
        return notes.length ? `${runId} (${notes.join(', ')})` : runId;
    });
    const configLabel = `${dataset}: ${config.action_space} / ${config.observation_type} / ${config.model_name}`;
    if (!window.confirm(`Move ALL ${runIds.length} run(s) with flag "${label}" in "${configLabel}" to trash?\n\n${runLines.join('\n')}`)) {
        return;
    }

    const btn = document.getElementById('delete-flag-filter-btn');
    const originalHtml = btn ? btn.innerHTML : null;
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Deleting...';
    }

    const moved = [];
    const pending = [];
    const errors = [];
    try {
        // Sequential on purpose: each delete clears shared server caches.
        for (const runId of runIds) {
            try {
                const params = new URLSearchParams();
                params.set('action_space', config.action_space);
                params.set('observation_type', config.observation_type);
                params.set('model_name', config.model_name);
                params.set('run_id', runId);
                const response = await fetch(`/api/delete-run?dataset=${encodeURIComponent(dataset)}`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
                    body: params.toString(),
                });
                const data = await response.json();
                if (!response.ok || data.error) {
                    throw new Error(data.error || `HTTP ${response.status}`);
                }
                moved.push(runId);
                if (data.delete_in_progress) pending.push(runId);
            } catch (err) {
                errors.push(`${runId}: ${err.message || err}`);
            }
        }
    } finally {
        if (btn) {
            btn.disabled = false;
            if (originalHtml !== null) btn.innerHTML = originalHtml;
        }
    }

    alert(`Moved ${moved.length} of ${runIds.length} run(s) to trash.` +
        (pending.length ? `\n${pending.length} move(s) still finishing in the background.` : '') +
        (errors.length ? `\nSkipped:\n${errors.join('\n')}` : ''));
    // Reload rather than patch client caches: the flag index, run list,
    // sidebar cache and in-flight fetches all go stale after a bulk delete.
    if (moved.length === 0) return;
    // Dataset switched in-page meanwhile: leave the new dataset's view alone.
    if (generation !== datasetGeneration) return;
    if (getConfigKey(getActiveConfigurationSelection()) === configKey && moved.includes(getConfigFromURL().run_id)) {
        updateURLWithConfig({ ...getConfigFromURL(), run_id: null });
    }
    window.location.reload();
}

async function deleteCurrentRun() {
    if (!currentRunId) {
        alert('No run selected to delete.');
        return;
    }
    const runId = currentRunId;
    const runsBeforeDelete = Array.isArray(availableRuns) ? [...availableRuns] : [];
    const deletedIndex = runsBeforeDelete.findIndex((r) => r.run_id === runId);
    const filteredRunsBeforeDelete = getFilteredRunsForSelectedFlag();
    const deletedFilteredIndex = filteredRunsBeforeDelete.findIndex((r) => r.run_id === runId);
    const config = getConfigFromURL();
    if (!config.action_space || !config.observation_type || !config.model_name) {
        alert('Please select a configuration before deleting a run.');
        return;
    }
    let forceDelete = false;
    if (currentConfig && currentConfig.run_id === runId && currentConfig.is_running === true) {
        if (!window.confirm('This run appears to be running (worker files exist). Force delete anyway?\n\nOnly do this if you already stopped the run and worker files are stale.')) {
            return;
        }
        forceDelete = true;
    }
    if (!window.confirm(`Move run ${runId} to trash? This will remove it from the monitor UI.`)) {
        return;
    }

    const deleteBtn = document.getElementById('delete-run-btn');
    const originalHtml = deleteBtn ? deleteBtn.innerHTML : null;
    if (deleteBtn) {
        deleteBtn.disabled = true;
        deleteBtn.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Deleting...';
    }

    const generation = datasetGeneration;
    try {
        const params = new URLSearchParams();
        params.set('action_space', config.action_space);
        params.set('observation_type', config.observation_type);
        params.set('model_name', config.model_name);
        params.set('run_id', runId);
        if (forceDelete) {
            params.set('force', '1');
        }

        const response = await fetch('/api/delete-run', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: params.toString(),
        });
        const data = await response.json();
        if (!response.ok || data.error) {
            if (data && data.is_running) {
                throw new Error('Cannot delete: worker files still present and force was not used.');
            }
            throw new Error(data.error || `HTTP ${response.status}`);
        }
        // Dataset switched in-page meanwhile: the UI now shows another dataset.
        if (generation !== datasetGeneration) {
            alert(`Moved run ${runId} to trash.`);
            return;
        }

        // Remove run from local list and jump to adjacent run.
        const remainingRuns = runsBeforeDelete.filter((r) => r.run_id !== runId);
        availableRuns = remainingRuns;
        removeRunFromClientCaches(runId);

        let targetRunId = data.next_run_id || null;
        if (targetRunId && !remainingRuns.some((r) => r.run_id === targetRunId)) {
            targetRunId = null;
        }
        const filteredRunsAfterDelete = getFilteredRunsForSelectedFlag();
        if (targetRunId && !filteredRunsAfterDelete.some((r) => r.run_id === targetRunId)) {
            targetRunId = null;
        }
        if (!targetRunId && filteredRunsAfterDelete.length > 0) {
            if (deletedFilteredIndex >= 0 && deletedFilteredIndex < filteredRunsAfterDelete.length) {
                targetRunId = filteredRunsAfterDelete[deletedFilteredIndex].run_id;
            } else {
                targetRunId = filteredRunsAfterDelete[filteredRunsAfterDelete.length - 1].run_id;
            }
        }
        if (!targetRunId && remainingRuns.length > 0) {
            if (deletedIndex >= 0 && deletedIndex < remainingRuns.length) {
                targetRunId = remainingRuns[deletedIndex].run_id;
            } else {
                targetRunId = remainingRuns[remainingRuns.length - 1].run_id;
            }
        }

        currentRunId = targetRunId;
        const newConfig = { ...config, run_id: targetRunId };
        updateURLWithConfig(newConfig);
        updateRunSelect();
        if (currentRunId !== targetRunId) {
            updateURLWithConfig({ ...config, run_id: currentRunId });
        }
        _updateFlagFilterGraying();

        fetchConfig();
        fetchTasks();
        fetchRunningTime();
    } catch (err) {
        console.error('Failed to delete run:', err);
        alert(`Failed to delete run: ${err.message || err}`);
    } finally {
        if (deleteBtn && originalHtml !== null) {
            deleteBtn.disabled = false;
            deleteBtn.innerHTML = originalHtml;
        }
    }
}

// Handle run change
function changeRun() {
    // Update URL
    const config = getConfigFromURL();
    config.run_id = currentRunId;
    updateURLWithConfig(config);

    // Invalidate stale vLLM data so old stats aren't shown while new data loads
    _vllmFetchGeneration++;
    if (_vllmSafetyTimeout) { clearTimeout(_vllmSafetyTimeout); _vllmSafetyTimeout = null; }
    window._vllmLastPolicy = {lines: []};
    window._vllmLastGrounding = {lines: []};
    window._vllmLastJudge = {lines: []};
    window._vllmRunIsActive = false;
    window._vllmSessionSince = null;
    _resetAggregateSinceResumeDefault();
    _resetAggregateDerivedConfigRows();
    // Clear the vLLM summary line immediately (the | X run, Y wait, ... part).
    // The full section (config flags + vLLM lines) will be rebuilt when the
    // aggregate API responds, but this removes stale live stats right away.
    for (const label of ['policy', 'grounding', 'judge']) {
        const el = document.getElementById(`vllm-summary-${label}`);
        if (el) el.innerHTML = '<span style="color:#555;font-size:10px;">loading…</span>';
    }

    // Refresh data for the new run.
    // fetchRunningTime rebuilds the vLLM section and calls _fetchVllmEngineStats
    // for active runs.  Also force a delayed re-fetch as a safety net in case the
    // aggregate handler's call gets swallowed by a race condition.
    fetchConfig();
    fetchTasks({ forceRefresh: true });
    fetchRunningTime();
    _vllmSafetyTimeout = setTimeout(() => { _vllmSafetyTimeout = null; if (window._vllmRunIsActive) _fetchVllmEngineStats(); }, 3000);
}

function jumpToBestCompletedRun() {
    const config = getActiveConfigurationSelection();

    if (!isConfigComplete(config)) {
        alert('Please select a configuration first');
        return;
    }

    // Build config key (same format as backend)
    const configKey = `${config.action_space}/${config.observation_type}/${config.model_name}`;

    console.log('Jumping to best run for config:', configKey);

    // Show loading state
    const button = document.getElementById('best-run-btn');
    const originalText = button.innerHTML;
    button.dataset.idleHtml = originalText;
    button.disabled = true;
    button.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Loading...';

    // Create abort controller for timeout
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 30000); // 30 second timeout

    // Build URL with current config to only compute for this config (much faster)
    const params = new URLSearchParams();
    params.set('action_space', config.action_space);
    params.set('observation_type', config.observation_type);
    params.set('model_name', config.model_name);
    // Include current run so in-progress run is considered with up-to-date completed count
    if (config.run_id) {
        params.set('current_run_id', config.run_id);
    }

    // Fetch best run for current config only (much faster than all configs)
    fetch(`/api/best-runs-per-config?${params.toString()}`, { signal: controller.signal })
        .then(response => {
            clearTimeout(timeoutId);
            if (!response.ok) {
                throw new Error(`HTTP error! status: ${response.status}`);
            }
            return response.json();
        })
        .then(data => {
            console.log('Best runs data:', data);

            // Check for error response
            if (data.error) {
                throw new Error(data.error);
            }

            const bestRun = data[configKey];
            if (!bestRun || !bestRun.run_id) {
                alert(`No completed runs found for configuration: ${configKey}`);
                button.disabled = false;
                button.innerHTML = originalText;
                return;
            }

            console.log('Best run found:', bestRun);

            // Update URL with the best run
            const newConfig = {
                action_space: config.action_space,
                observation_type: config.observation_type,
                model_name: config.model_name,
                run_id: bestRun.run_id
            };

            // Update URL first
            updateURLWithConfig(newConfig);

            // Set current run ID
            currentRunId = bestRun.run_id;
            _resetAggregateSinceResumeDefault();

            // Refresh runs list first, then update list and refresh data
            fetchAvailableRuns().then(() => {
                currentRunId = bestRun.run_id;
                selectRunInList(bestRun.run_id);

                // Refresh data for the new run
                fetchConfig();
                fetchTasks();
                fetchRunningTime();

                // Restore button
                button.disabled = false;
                button.innerHTML = originalText;
            });
        })
        .catch(error => {
            clearTimeout(timeoutId);
            console.error('Error fetching best runs:', error);

            // Restore button
            button.disabled = false;
            button.innerHTML = originalText;

            if (error.name === 'AbortError') {
                alert('Request timed out. The best runs endpoint may be slow. Please try again or check server logs.');
            } else {
                alert(`Failed to fetch best completed run: ${error.message}`);
            }
        });
}
