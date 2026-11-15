let availableRunCountResponseSeq = new Map();

function runCountResponseKey(configKey, runId) {
    return `${configKey || ''}::${runId || ''}`;
}

function noteRunCountResponse(run, configKey, responseSeq) {
    if (!run || typeof run.run_id !== 'string') return;
    const hasCount = (
        typeof run.completed_count === 'number' ||
        typeof run.total_count === 'number' ||
        run.completion_summary_stale === true
    );
    if (!hasCount) return;
    const key = runCountResponseKey(configKey, run.run_id);
    const priorSeq = availableRunCountResponseSeq.get(key);
    if (priorSeq === undefined || responseSeq >= priorSeq) {
        availableRunCountResponseSeq.set(key, responseSeq);
    }
}

function noteRunCountResponses(runs, configKey, responseSeq) {
    if (!Array.isArray(runs)) return;
    runs.forEach(run => noteRunCountResponse(run, configKey, responseSeq));
}

function canApplyRunCountResponse(runId, configKey, responseSeq) {
    const priorSeq = availableRunCountResponseSeq.get(
        runCountResponseKey(configKey, runId),
    );
    return priorSeq === undefined || responseSeq >= priorSeq;
}

function fetchAvailableRuns(options = {}) {
    // URL params are authoritative on first page load. Otherwise use the
    // currently selected config-list item, then fall back to the first config.
    const config = options.config || getActiveConfigurationSelection();
    const requestGeneration = options.generation ?? null;
    const requestConfigKey = getConfigKey(config);
    const loadSummary = options.loadSummary !== false;
    const forceRefresh = options.forceRefresh === true;
    const requestSeq = options.requestSeq ?? ++availableRunsRequestSeq;
    const summaryLimit = Number.isFinite(options.summaryLimit)
        ? Math.max(0, Math.floor(options.summaryLimit))
        : null;
    const summaryRunIds = normalizeRunIdList(options.summaryRunIds, RUN_LIST_TARGETED_SUMMARY_LIMIT);
    const deferTargetedSummary = (
        options.includeSummary !== true &&
        Boolean(config && config.run_id) &&
        summaryRunIds.length > 0
    );
    const includeSummary = (
        options.includeSummary === true ||
        (summaryRunIds.length > 0 && options.loadSummary !== false && !deferTargetedSummary)
    );
    const currentRunIsAvailable = (
        Boolean(currentRunId) &&
        availableRunsConfigKey === requestConfigKey &&
        Array.isArray(availableRuns) &&
        availableRuns.some(run => run && run.run_id === currentRunId)
    );
    const pendingTargetedSummary = !includeSummary && loadSummary && deferTargetedSummary;
    const pendingAutoSelectedSummary = (
        !includeSummary &&
        loadSummary &&
        !currentRunIsAvailable
    );

    if (!isConfigComplete(config)) {
        availableRuns = [];
        availableRunsConfigKey = null;
        updateRunSelect();
        return Promise.resolve([]);
    }

    // Build URL with config params
    const params = new URLSearchParams();
    params.set('action_space', config.action_space);
    params.set('observation_type', config.observation_type);
    params.set('model_name', config.model_name);
    params.set('summary', includeSummary ? '1' : '0');
    if (includeSummary && summaryLimit !== null) {
        params.set('summary_limit', String(summaryLimit));
    }
    if (summaryRunIds.length > 0) {
        params.set('summary_run_ids', summaryRunIds.join(','));
    }
    if (forceRefresh) {
        params.set('force_refresh', '1');
    }

    const url = `/api/available-runs?${params.toString()}`;

    return fetch(url)
        .then(response => response.json())
        .then(data => {
            if (isStaleConfigResponse(requestGeneration, requestConfigKey)) {
                return data;
            }
            if (requestSeq < availableRunsLastAppliedSeq) {
                if (includeSummary) {
                    mergeRunCompletionSummaries(data, requestConfigKey, requestSeq);
                }
                return data;
            }
            availableRunsLastAppliedSeq = requestSeq;
            noteRunCountResponses(data, requestConfigKey, requestSeq);
            const responseRuns = Array.isArray(data)
                ? data.map(run => {
                    const nextRun = { ...run };
                    if (
                        pendingTargetedSummary &&
                        summaryRunIds.includes(nextRun.run_id)
                    ) {
                        delete nextRun.completed_count;
                        delete nextRun.total_count;
                        nextRun.completion_summary_stale = true;
                    }
                    const hasCount = (
                        typeof nextRun.completed_count === 'number' ||
                        typeof nextRun.total_count === 'number' ||
                        nextRun.completion_summary_stale === true
                    );
                    if (
                        hasCount &&
                        !canApplyRunCountResponse(
                            nextRun.run_id,
                            requestConfigKey,
                            requestSeq,
                        )
                    ) {
                        delete nextRun.completed_count;
                        delete nextRun.total_count;
                        delete nextRun.completion_summary_stale;
                    }
                    return nextRun;
                })
                : data;
            const existingRunById = (
                requestConfigKey &&
                availableRunsConfigKey === requestConfigKey &&
                Array.isArray(availableRuns)
            )
                ? new Map(availableRuns.map(run => [run.run_id, run]))
                : null;
            availableRuns = existingRunById
                ? responseRuns.map(nextRun => {
                    const existing = existingRunById.get(nextRun.run_id);
                    if (!existing) return nextRun;
                    if (nextRun.completion_summary_stale === true) {
                        delete nextRun.completed_count;
                        delete nextRun.total_count;
                    }
                    mergeRunCountFields(nextRun, existing);
                    return nextRun;
                })
                : responseRuns;
            availableRunsConfigKey = requestConfigKey;
            if (pendingAutoSelectedSummary) {
                const filteredRuns = getFilteredRunsForSelectedFlag();
                const requestedRunIsVisible = (
                    config?.run_id &&
                    filteredRuns.some(run => run && run.run_id === config.run_id)
                );
                const autoSelectedRun = requestedRunIsVisible ? null : filteredRuns[0];
                if (autoSelectedRun) {
                    availableRuns = availableRuns.map(run => {
                        if (!run || run.run_id !== autoSelectedRun.run_id) return run;
                        const nextRun = { ...run };
                        delete nextRun.completed_count;
                        delete nextRun.total_count;
                        nextRun.completion_summary_stale = true;
                        return nextRun;
                    });
                }
            }
            updateSidebarDataCache(requestConfigKey, { runs: availableRuns });
            const previousRunId = currentRunId;
            const selectionChanged = updateRunSelect();
            syncCurrentConfigRunStateFromAvailableRuns();
            maybeCommitPendingAutoRunChange(selectionChanged, previousRunId);
            if (
                !includeSummary &&
                loadSummary &&
                (summaryRunIds.length === 0 || deferTargetedSummary)
            ) {
                if (!isStaleConfigResponse(requestGeneration, requestConfigKey)) {
                    const targetedSummaryRunIds = normalizeRunIdList(
                        [...summaryRunIds, ...getFastRunSummaryRunIds()],
                        RUN_LIST_TARGETED_SUMMARY_LIMIT,
                    );
                    if (targetedSummaryRunIds.length === 0) return data;
                    fetchAvailableRuns({
                        ...options,
                        includeSummary: true,
                        loadSummary: false,
                        requestSeq,
                        summaryRunIds: targetedSummaryRunIds,
                        summaryLimit: null,
                    });
                }
            }
            return data;
        })
        .catch(error => {
            console.error('Error fetching available runs:', error);
            return [];
        });
}

function getVisibleRunListRunIds() {
    const list = document.getElementById('run-list');
    if (!list || typeof list.querySelectorAll !== 'function') return [];

    const items = Array.from(list.querySelectorAll('.run-list-item'));
    if (items.length === 0 || typeof list.getBoundingClientRect !== 'function') {
        return [];
    }

    let listRect;
    try {
        listRect = list.getBoundingClientRect();
    } catch (e) {
        return [];
    }
    if (!listRect) return [];

    const listTop = Number(listRect.top);
    const listBottom = Number(listRect.bottom);
    const fallbackHeight = Number(list.clientHeight);
    const viewportTop = Number.isFinite(listTop) ? listTop : 0;
    const viewportBottom = (
        Number.isFinite(listBottom) && listBottom > viewportTop
    )
        ? listBottom
        : viewportTop + (Number.isFinite(fallbackHeight) ? fallbackHeight : 0);
    if (viewportBottom <= viewportTop) return [];

    const visibleRunIds = [];
    for (const item of items) {
        const runId = item && item.dataset ? item.dataset.runId : null;
        if (!runId || typeof item.getBoundingClientRect !== 'function') continue;
        let itemRect;
        try {
            itemRect = item.getBoundingClientRect();
        } catch (e) {
            continue;
        }
        const itemTop = Number(itemRect && itemRect.top);
        const itemBottom = Number(itemRect && itemRect.bottom);
        if (!Number.isFinite(itemTop) || !Number.isFinite(itemBottom)) continue;
        if (itemBottom >= viewportTop && itemTop <= viewportBottom) {
            visibleRunIds.push(runId);
        }
    }
    return normalizeRunIdList(visibleRunIds, RUN_LIST_TARGETED_SUMMARY_LIMIT);
}

function getFastRunSummaryRunIds() {
    const runIds = [];
    if (currentRunId) runIds.push(currentRunId);

    getVisibleRunListRunIds().forEach(runId => runIds.push(runId));

    const filteredRuns = getFilteredRunsForSelectedFlag();
    filteredRuns.slice(0, RUN_LIST_FAST_SUMMARY_LIMIT).forEach(run => {
        if (run && run.run_id) runIds.push(run.run_id);
    });

    return normalizeRunIdList(runIds, RUN_LIST_TARGETED_SUMMARY_LIMIT);
}

function refreshVisibleRunSummaries() {
    const summaryRunIds = getFastRunSummaryRunIds();
    if (summaryRunIds.length === 0) return Promise.resolve([]);
    return fetchAvailableRuns({
        includeSummary: true,
        loadSummary: false,
        summaryRunIds,
    });
}

function syncCurrentConfigRunStateFromAvailableRuns() {
    if (!currentConfig || !currentRunId || !Array.isArray(availableRuns)) return;
    const selectedRun = availableRuns.find(run => run && run.run_id === currentRunId);
    if (!selectedRun) return;
    const configKey = getConfigKey(currentConfig);
    if (availableRunsConfigKey && configKey && availableRunsConfigKey !== configKey) return;
    currentConfig = {
        ...currentConfig,
        run_id: currentRunId,
        is_running: selectedRun.is_running === true,
    };
}

function syncCurrentRunListEntry({ completedCount, totalCount, isRunning } = {}) {
    const activeConfigKey = getConfigKey(getActiveConfigurationSelection());
    if (
        !currentRunId ||
        !activeConfigKey ||
        availableRunsConfigKey !== activeConfigKey ||
        !Array.isArray(availableRuns)
    ) {
        return;
    }

    let changed = false;
    availableRuns = availableRuns.map(run => {
        if (!run || run.run_id !== currentRunId) return run;

        const nextRun = { ...run };
        if (nextRun.completion_summary_stale === true) {
            delete nextRun.completed_count;
            delete nextRun.total_count;
        }
        if (
            typeof completedCount === 'number' &&
            Number.isFinite(completedCount) &&
            nextRun.completed_count !== completedCount
        ) {
            nextRun.completed_count = completedCount;
            changed = true;
        }
        if (
            typeof totalCount === 'number' &&
            Number.isFinite(totalCount) &&
            nextRun.total_count !== totalCount
        ) {
            nextRun.total_count = totalCount;
            changed = true;
        }
        if (
            typeof isRunning === 'boolean' &&
            nextRun.is_running !== isRunning
        ) {
            nextRun.is_running = isRunning;
            changed = true;
        }
        if (nextRun.completion_summary_stale === true) {
            delete nextRun.completion_summary_stale;
            changed = true;
        }

        return nextRun;
    });

    if (!changed) return;

    if (
        typeof completedCount === 'number' ||
        typeof totalCount === 'number'
    ) {
        const revision = ++availableRunsRequestSeq;
        noteRunCountResponse(
            {
                run_id: currentRunId,
                completed_count: completedCount,
                total_count: totalCount,
            },
            activeConfigKey,
            revision,
        );
    }

    const previousRunId = currentRunId;
    const selectionChanged = updateRunSelect();
    maybeCommitPendingAutoRunChange(selectionChanged, previousRunId);
}

function mergeRunCompletionSummaries(
    summaryRuns,
    requestConfigKey,
    responseSeq = availableRunsLastAppliedSeq,
) {
    if (
        !requestConfigKey ||
        availableRunsConfigKey !== requestConfigKey ||
        !Array.isArray(availableRuns) ||
        !Array.isArray(summaryRuns)
    ) {
        return false;
    }

    const summaryByRunId = new Map();
    summaryRuns.forEach(run => {
        if (!run || typeof run.run_id !== 'string') return;
        const hasCompleted = typeof run.completed_count === 'number';
        const hasTotal = typeof run.total_count === 'number';
        if (!hasCompleted && !hasTotal) return;
        summaryByRunId.set(run.run_id, run);
    });
    if (summaryByRunId.size === 0) return false;

    let changed = false;
    availableRuns = availableRuns.map(run => {
        if (!run || typeof run.run_id !== 'string') return run;
        const summary = summaryByRunId.get(run.run_id);
        if (!summary) return run;
        if (!canApplyRunCountResponse(run.run_id, requestConfigKey, responseSeq)) {
            return run;
        }

        const nextRun = { ...run };
        if (shouldKeepExistingPartialRunCount(nextRun, summary)) {
            return nextRun;
        }
        if (
            typeof summary.completed_count === 'number' &&
            nextRun.completed_count !== summary.completed_count
        ) {
            nextRun.completed_count = summary.completed_count;
            delete nextRun.completion_summary_stale;
            changed = true;
        }
        if (
            typeof summary.total_count === 'number' &&
            nextRun.total_count !== summary.total_count
        ) {
            nextRun.total_count = summary.total_count;
            delete nextRun.completion_summary_stale;
            changed = true;
        }
        if (
            nextRun.completion_summary_stale === true &&
            (typeof summary.completed_count === 'number' ||
                typeof summary.total_count === 'number')
        ) {
            delete nextRun.completion_summary_stale;
            changed = true;
        }
        noteRunCountResponse(nextRun, requestConfigKey, responseSeq);
        return nextRun;
    });

    if (!changed) return false;

    updateSidebarDataCache(requestConfigKey, { runs: availableRuns });
    const previousRunId = currentRunId;
    const selectionChanged = updateRunSelect();
    syncCurrentConfigRunStateFromAvailableRuns();
    maybeCommitPendingAutoRunChange(selectionChanged, previousRunId);
    return true;
}

function removeRunFromClientCaches(runId) {
    if (!runId) return;

    if (flagLabelByRunId && typeof flagLabelByRunId.delete === 'function') {
        flagLabelByRunId.delete(runId);
    }

    if (flagSummaryData && Array.isArray(flagSummaryData.groups)) {
        const nextGroups = flagSummaryData.groups
            .map(group => {
                const nextGroup = { ...group };
                if (Array.isArray(group.runs)) {
                    nextGroup.runs = group.runs.filter(run => run && run.run_id !== runId);
                    if (typeof nextGroup.total_runs === 'number') {
                        nextGroup.total_runs = nextGroup.runs.length;
                    }
                    if (typeof nextGroup.n_runs === 'number') {
                        nextGroup.n_runs = nextGroup.runs.filter(run => run && run.is_complete === true).length;
                    }
                }
                if (Array.isArray(group.run_ids)) {
                    nextGroup.run_ids = group.run_ids.filter(id => id !== runId);
                }
                return nextGroup;
            })
            .filter(group => {
                const hasRuns = !Array.isArray(group.runs) || group.runs.length > 0;
                const hasRunIds = !Array.isArray(group.run_ids) || group.run_ids.length > 0;
                return hasRuns && hasRunIds;
            });

        flagSummaryData = { ...flagSummaryData, groups: nextGroups };
        _indexFlagLabelGroups(nextGroups);
        _renderFlagFilterList(nextGroups);
    }

    if (argFilterData && Array.isArray(argFilterData.runs)) {
        argFilterData = {
            ...argFilterData,
            runs: argFilterData.runs.filter(run => run && run.run_id !== runId),
        };
    }
}

function getSelectedActiveRunFallback() {
    const config = getActiveConfigurationSelection();
    const runId = currentRunId || getConfigFromURL().run_id;
    const run = getSelectedActiveRunCandidate(runId, config);
    if (!run) return null;

    if (selectedFlagFilter !== null && run.flag_label !== selectedFlagFilter) {
        return null;
    }

    const activeFilters = Object.entries(selectedArgFilters || {})
        .filter(([, value]) => value);
    if (activeFilters.length > 0) {
        const runFilters = getArgFiltersForRun(run.run_id) || normalizeArgFilterMap(run.arg_filters);
        if (!runFilters) return null;
        for (const [key, value] of activeFilters) {
            if (!Object.prototype.hasOwnProperty.call(runFilters, key)) {
                return null;
            }
            if (_normalizeArgFilterValue(runFilters[key]) !== value) {
                return null;
            }
        }
    }

    return {
        ...run,
        timestamp: run.timestamp || run.run_id.replace(/^run_/, ''),
        is_running: true,
    };
}

function includeSelectedActiveRunFallback(runs) {
    const currentRuns = Array.isArray(runs) ? runs : [];
    const fallback = getSelectedActiveRunFallback();
    if (!fallback || currentRuns.some(run => run && run.run_id === fallback.run_id)) {
        return currentRuns;
    }
    return [...currentRuns, fallback];
}

function getFilteredRunsForSelectedFlag() {
    const activeConfigKey = getConfigKey(getActiveConfigurationSelection());
    const argMatchIds = _getArgFilterMatchingRunIds();  // null if no arg filter

    if (selectedFlagFilter === null) {
        if (!activeConfigKey || availableRunsConfigKey !== activeConfigKey) {
            return [];
        }
        let runs = availableRuns;
        if (argMatchIds) {
            runs = runs.filter(r => argMatchIds.has(r.run_id));
        }
        return sortRunsNewestFirst(includeSelectedActiveRunFallback(runs));
    }

    const group = flagSummaryData && Array.isArray(flagSummaryData.groups)
        ? flagSummaryData.groups.find(g => g.label === selectedFlagFilter)
        : null;
    if (
        !activeConfigKey ||
        flagSummaryConfigKey !== activeConfigKey ||
        !flagSummaryData ||
        !flagSummaryData.groups ||
        !group ||
        !Array.isArray(group.runs)
    ) {
        if (
            availableRunsConfigKey !== activeConfigKey ||
            !Array.isArray(availableRuns) ||
            !(flagLabelByRunId instanceof Map) ||
            flagLabelByRunId.size === 0
        ) {
            return sortRunsNewestFirst(includeSelectedActiveRunFallback([]));
        }
        let fastRuns = availableRuns.filter(run =>
            run && getFlagLabelForRun(run.run_id) === selectedFlagFilter
        );
        if (argMatchIds) {
            fastRuns = fastRuns.filter(r => argMatchIds.has(r.run_id));
        }
        return sortRunsNewestFirst(includeSelectedActiveRunFallback(fastRuns));
    }

    const availableRunMap = availableRunsConfigKey === activeConfigKey
        ? new Map(availableRuns.map(run => [run.run_id, run]))
        : new Map();
    let mergedRuns = group.runs.map(summaryRun =>
        buildFallbackRunFromSummary(summaryRun, availableRunMap.get(summaryRun.run_id))
    );
    if (argMatchIds) {
        mergedRuns = mergedRuns.filter(r => argMatchIds.has(r.run_id));
    }

    return sortRunsNewestFirst(includeSelectedActiveRunFallback(mergedRuns));
}

function isRunListLoading() {
    const activeConfigKey = getConfigKey(getActiveConfigurationSelection());
    if (!activeConfigKey) return false;
    if (selectedFlagFilter !== null) {
        if (flagSummaryConfigKey === activeConfigKey) return false;
        return !(
            availableRunsConfigKey === activeConfigKey &&
            flagLabelByRunId instanceof Map &&
            flagLabelByRunId.size > 0
        );
    }
    return availableRunsConfigKey !== activeConfigKey;
}
