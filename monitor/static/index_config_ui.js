function fetchAvailableConfigs(options = {}) {
    const params = new URLSearchParams();
    if (options.scan === false) {
        params.set('scan', '0');
        const config = getActiveConfigurationSelection();
        if (config && config.action_space) params.set('action_space', config.action_space);
        if (config && config.observation_type) params.set('observation_type', config.observation_type);
        if (config && config.model_name) params.set('model_name', config.model_name);
        if (config && (config.run_id || currentRunId)) params.set('run_id', config.run_id || currentRunId);
    }
    const url = params.toString() ? `/api/available-configs?${params.toString()}` : '/api/available-configs';
    return fetch(url)
        .then(response => response.json())
        .then(data => {
            availableConfigs = Array.isArray(data) ? data : [];
            populateConfigList();
            return data;
        })
        .catch(error => {
            console.error('Error fetching available configs:', error);
            return [];
        });
}

function fetchActiveRuns(options = {}) {
    const requestSeq = ++activeRunsRequestSeq;
    const forceRefresh = options.forceRefresh === true;
    const params = new URLSearchParams();
    params.set('scope', 'all');
    if (forceRefresh) params.set('force_refresh', '1');
    if (options.scan === false) params.set('scan', '0');
    const url = params.toString() ? `/api/active-runs?${params.toString()}` : '/api/active-runs';

    return fetch(url)
        .then(response => response.json())
        .then(data => {
            if (requestSeq !== activeRunsRequestSeq) return data;
            activeRuns = Array.isArray(data) ? data : [];
            renderActiveRunList();
            refreshSelectedActiveRunSidebarData();
            return data;
        })
        .catch(error => {
            console.error('Error fetching active runs:', error);
            activeRuns = [];
            renderActiveRunList([], { error: true });
            return [];
        });
}

function ensureActiveRunConfigLoaded(run) {
    const config = {
        action_space: run.action_space,
        observation_type: run.observation_type,
        model_name: run.model_name,
        run_count: null,
        active_run_count: getActiveRunConfigCount(run),
        has_active_run: true,
    };
    let configIndex = getConfigIndex(config);
    if (configIndex >= 0) return configIndex;

    availableConfigs.unshift(config);
    populateConfigList();
    return 0;
}

function selectActiveRun(run) {
    if (!run || !run.run_id) return;
    const datasetChanged = !!run.dataset && run.dataset !== currentDataset;
    if (datasetChanged) switchDatasetInPage(run.dataset);
    const configIndex = ensureActiveRunConfigLoaded(run);
    const runConfig = {
        action_space: run.action_space,
        observation_type: run.observation_type,
        model_name: run.model_name,
        run_id: run.run_id,
        active_host: getActiveRunHost(run),
    };
    const runConfigKey = getConfigKey(runConfig);
    const currentConfigKey = getConfigKey(getActiveConfigurationSelection());

    currentRunId = run.run_id;
    selectedActiveRunKey = getActiveRunKey(runConfig);
    updateURLWithConfig(runConfig, { activeHost: getActiveRunHost(run) });
    renderActiveRunList();

    if (!datasetChanged && runConfigKey === currentConfigKey) {
        selectConfigInList(configIndex);
        maybeSyncArgFiltersToRun(run, { updateRunList: false });
        maybeSyncFlagFilterToRun(run.run_id, run.flag_label || null, { updateRunList: false });
        selectRunInList(run.run_id, {
            syncFlagFilter: false,
            scrollIntoView: false,
        });
        selectedActiveRunKey = getActiveRunKey(runConfig);
        renderActiveRunList();
        changeRun();
        refreshSidebarDataForActiveRun(run, { forceRefresh: true });
        return;
    }

    changeConfiguration(configIndex, run.run_id, run.flag_label || null, run.arg_filters || null);
    // changeConfiguration() rewrites the URL without the clicked run's host.
    updateURLWithConfig({ ...getConfigFromURL(), run_id: run.run_id }, { activeHost: getActiveRunHost(run) });
    selectedActiveRunKey = getActiveRunKey(runConfig);
    renderActiveRunList();
    if (datasetChanged) {
        // Same fast-then-full config list load as the initial page load.
        fetchAvailableConfigs({ scan: false }).finally(() => {
            fetchAvailableConfigs({ scan: true });
        });
    }
}

function renderActiveRunList(runs = null, options = {}) {
    const list = document.getElementById('active-run-list');
    if (!list) return;

    const runsToRender = Array.isArray(runs) ? runs : activeRuns;
    const previousScrollTop = list.scrollTop;
    const restoreScroll = () => {
        list.scrollTop = previousScrollTop;
    };
    list.innerHTML = '';

    if (options.error) {
        list.innerHTML = '<div class="run-list-empty" style="color: #f88;">Error loading active runs</div>';
        restoreScroll();
        return;
    }

    if (runsToRender.length === 0) {
        list.innerHTML = '<div class="run-list-empty">No active runs</div>';
        restoreScroll();
        return;
    }

    const currentConfigKey = getConfigKey(getActiveConfigurationSelection());
    const selectedActiveKeyPresent = !!(
        selectedActiveRunKey &&
        runsToRender.some(run => getActiveRunKey(run) === selectedActiveRunKey)
    );
    runsToRender.forEach(run => {
        const item = document.createElement('div');
        item.className = 'run-list-item active-run-item';

        const runConfigKey = getConfigKey(run);
        const runKey = getActiveRunKey(run);
        const currentRunKey = getActiveRunKey({
            ...getActiveConfigurationSelection(),
            run_id: currentRunId,
        });
        const isSelected = (!run.dataset || run.dataset === currentDataset) && (selectedActiveKeyPresent
            ? runKey === selectedActiveRunKey
            : (
                runKey === selectedActiveRunKey ||
                runKey === currentRunKey ||
                (!getActiveRunHost(getActiveConfigurationSelection()) &&
                    run.run_id === currentRunId && runConfigKey === currentConfigKey)
            ));
        if (runKey && isSelected) {
            item.classList.add('selected');
        }

        const titleRow = document.createElement('div');
        titleRow.className = 'active-run-title-row';

        const badge = document.createElement('span');
        badge.className = 'run-running-badge';
        badge.title = 'Running';
        titleRow.appendChild(badge);

        const runId = document.createElement('span');
        runId.className = 'active-run-id';
        runId.textContent = formatActiveRunTitle(run);
        titleRow.appendChild(runId);
        item.appendChild(titleRow);

        const meta = document.createElement('span');
        meta.className = 'active-run-meta';
        const commandKey = formatActiveRunHostSummary(run);
        meta.textContent = `${run.dataset || currentDataset} · ${formatConfigDisplayName(run)}${commandKey ? ` · ${commandKey}` : ''}`;
        item.appendChild(meta);

        item.addEventListener('click', () => selectActiveRun(run));
        list.appendChild(item);
    });
    restoreScroll();
}

function showCurrentConfigInConfigList(config) {
    if (!isConfigComplete(config) || availableConfigs.length > 0) return;
    const list = getConfigListElement();
    if (!list) return;
    availableConfigs = [{
        ...config,
        run_count: null,
        active_run_count: config.is_running === true ? 1 : null,
        has_active_run: config.is_running === true,
    }];
    populateConfigList();
}

function populateConfigList() {
    const list = getConfigListElement();
    if (!list) return;

    list.innerHTML = '';

    if (availableConfigs.length === 0) {
        list.innerHTML = '<div class="run-list-empty">No configurations found in results directory</div>';
        return;
    }

    const urlConfig = getConfigFromURL();
    let selectedIndex = getConfigIndex(urlConfig);

    if (selectedIndex === -1 && currentConfig) {
        selectedIndex = getConfigIndex(currentConfig);
    }
    if (selectedIndex === -1) {
        selectedIndex = 0;
    }

    availableConfigs.forEach((config, index) => {
        const item = document.createElement('div');
        item.className = 'run-list-item config-list-item';
        item.dataset.configIndex = index;

        if (config.has_active_run) {
            const dot = document.createElement('span');
            dot.className = 'config-active-dot';
            dot.title = 'Has running VMs';
            item.appendChild(dot);
        }

        const label = document.createElement('span');
        label.className = 'config-list-label';
        label.textContent = formatConfigDisplayName(config);
        item.appendChild(label);

        const meta = document.createElement('span');
        meta.className = 'config-list-meta';
        if (typeof config.run_count === 'number') {
            const runCount = config.run_count;
            meta.textContent = `${runCount} run${runCount === 1 ? '' : 's'}`;
        } else if (typeof config.active_run_count === 'number') {
            meta.textContent = `${config.active_run_count} active`;
        } else {
            meta.textContent = 'loading...';
        }
        item.appendChild(meta);

        if (index === selectedIndex) {
            item.classList.add('selected');
        }

        item.addEventListener('click', () => {
            changeConfiguration(index);
        });

        list.appendChild(item);
    });

    selectConfigInList(selectedIndex);
}

function jumpToRunById(query) {
    query = (query || '').trim();
    if (!query) return;

    const statusEl = document.getElementById('run-search-status');
    const showStatus = (msg, color) => {
        if (!statusEl) return;
        statusEl.style.display = 'block';
        statusEl.style.color = color || '#888';
        statusEl.textContent = msg;
    };
    showStatus('Searching...', '#888');

    fetch(`/api/find-run?run_id=${encodeURIComponent(query)}`)
        .then(r => {
            if (!r.ok) throw new Error('not found');
            return r.json();
        })
        .then(data => {
            const matches = data.matches || [];
            if (matches.length === 0) {
                showStatus('No matching run found.', '#f66');
                return;
            }
            // If multiple matches, pick first (or exact match)
            const match = matches.find(m => m.run_id === query) ||
                          matches.find(m => m.run_id === `run_${query}`) ||
                          matches[0];

            showStatus(`Found: ${match.model_name} → ${match.flag_label}`, '#8f8');

            // Find the config index in availableConfigs
            const configIdx = availableConfigs.findIndex(c =>
                c.action_space === match.action_space &&
                c.observation_type === match.observation_type &&
                c.model_name === match.model_name
            );

            if (configIdx < 0) {
                showStatus('Config not loaded yet. Try refreshing.', '#f66');
                return;
            }

            const targetRunId = match.run_id;
            const currentUrlConfig = getConfigFromURL();
            const sameConfig = currentUrlConfig.action_space === match.action_space &&
                               currentUrlConfig.observation_type === match.observation_type &&
                               currentUrlConfig.model_name === match.model_name;

            if (sameConfig) {
                // Already on this config — select the flag filter and run
                selectedFlagFilter = match.flag_label || null;
                const groups = (flagSummaryData && flagSummaryData.groups) || [];
                _renderFlagFilterList(groups);
                updateRunSelect();
                selectRunInList(targetRunId);
                updateURLWithConfig({
                    action_space: match.action_space,
                    observation_type: match.observation_type,
                    model_name: match.model_name,
                    run_id: targetRunId,
                });
                changeRun();
            } else {
                // Different config — trigger full config change with target run + flag
                changeConfiguration(configIdx, targetRunId, match.flag_label);
            }
        })
        .catch(() => {
            showStatus('No matching run found.', '#f66');
        });
}

function changeConfiguration(selectedIndex = null, targetRunId = null, targetFlagLabel = null, targetArgFilters = null) {
    const resolvedIndex = Number.isInteger(selectedIndex) ? selectedIndex : getSelectedConfigIndex();

    if (resolvedIndex < 0 || resolvedIndex >= availableConfigs.length) {
        return;
    }

    const selectedConfig = availableConfigs[resolvedIndex];
    const urlConfig = getConfigFromURL();
    if (!targetRunId && isConfigComplete(urlConfig) && configsMatch(selectedConfig, urlConfig)) {
        selectConfigInList(resolvedIndex);
        return;
    }

    selectConfigInList(resolvedIndex);

    // Clear run_id when changing config (will select most recent run)
    currentRunId = targetRunId || null;
    resetConfigSelectionSidebar(targetFlagLabel || null, targetArgFilters || null);

    // Invalidate stale vLLM data and clear visible summary immediately
    _vllmFetchGeneration++;
    if (_vllmSafetyTimeout) { clearTimeout(_vllmSafetyTimeout); _vllmSafetyTimeout = null; }
    window._vllmLastPolicy = {lines: []};
    window._vllmLastGrounding = {lines: []};
    window._vllmLastJudge = {lines: []};
    window._vllmRunIsActive = false;
    for (const label of ['policy', 'grounding', 'judge']) {
        const el = document.getElementById(`vllm-summary-${label}`);
        if (el) el.innerHTML = '<span style="color:#555;font-size:10px;">loading…</span>';
    }

    const nextConfig = {
        action_space: selectedConfig.action_space,
        observation_type: selectedConfig.observation_type,
        model_name: selectedConfig.model_name,
        run_id: targetRunId || null,
    };

    // Update URL parameters
    updateURLWithConfig(nextConfig);

    refreshConfigSelectionData(nextConfig, () => {
        _vllmSafetyTimeout = setTimeout(() => { _vllmSafetyTimeout = null; if (window._vllmRunIsActive) _fetchVllmEngineStats(); }, 3000);
    });
}

function fetchConfig() {
    // Check URL parameters first
    const urlConfig = getConfigFromURL();
    const requestSeq = ++configFetchRequestSeq;

    if (urlConfig.action_space && urlConfig.observation_type && urlConfig.model_name) {
        // Use config from URL and fetch detailed info (include run_id so we get that run's args.json)
        const params = new URLSearchParams();
        params.set('action_space', urlConfig.action_space);
        params.set('observation_type', urlConfig.observation_type);
        params.set('model_name', urlConfig.model_name);
        const requestRunId = urlConfig.run_id || currentRunId || null;
        if (urlConfig.run_id || currentRunId) {
            params.set('run_id', requestRunId);
        }
        const requestConfig = { ...urlConfig, run_id: requestRunId };

        return fetch(`/api/current-config?${params.toString()}`)
            .then(response => response.json())
            .then(data => {
                if (isStaleCurrentConfigResponse(requestSeq, requestConfig)) {
                    return data;
                }
                currentConfig = data;
                currentRunId = data.run_id || null;
                displayConfig(data);
                showCurrentConfigInConfigList(data);
                updateConfigListSelection();
                if (!urlConfig.run_id && data.run_id) {
                    updateURLWithConfig({
                        ...urlConfig,
                        run_id: data.run_id,
                    });
                }
                return data;
            })
            .catch(error => {
                console.error('Error fetching config:', error);
                if (requestSeq === configFetchRequestSeq) {
                    displayConfigError();
                }
            });
    } else {
        // Fallback to default config from server
        return fetch('/api/current-config')
            .then(response => response.json())
            .then(data => {
                if (
                    requestSeq !== configFetchRequestSeq ||
                    isConfigComplete(getConfigFromURL())
                ) {
                    return data;
                }
                currentConfig = data;
                currentRunId = data.run_id || null;
                displayConfig(data);
                showCurrentConfigInConfigList(data);
                updateConfigListSelection();
                // Update URL with current config
                updateURLWithConfig(data);
                return data;
            })
            .catch(error => {
                console.error('Error fetching config:', error);
                if (requestSeq === configFetchRequestSeq) {
                    displayConfigError();
                }
            });
    }
}

function updateConfigListSelection() {
    if (!currentConfig || availableConfigs.length === 0) return;

    const currentConfigIndex = getConfigIndex(currentConfig);

    if (currentConfigIndex !== -1) {
        selectConfigInList(currentConfigIndex);
    } else {
        if (availableConfigs.length > 0) {
            selectConfigInList(0);
            console.warn('Current config not found in available configs, defaulting to first available config');
        }
    }
}

function displayConfig(config) {
    // Running and Server first (from current run_id)
    const runningEl = document.getElementById('config-running');
    const serverEl = document.getElementById('config-server');
    if (runningEl) runningEl.textContent = config.hasOwnProperty('is_running') ? (config.is_running ? 'Yes' : 'No') : '—';
    if (serverEl) serverEl.textContent = (config.server != null && config.server !== '') ? config.server : 'None';

    const deleteBtn = document.getElementById('delete-run-btn');
    if (deleteBtn) {
        const isRunning = config && config.is_running === true;
        deleteBtn.disabled = isRunning;
        deleteBtn.title = isRunning ? 'Cannot delete a RUNNING run. Stop it first.' : '';
    }

    document.getElementById('action-space').textContent = config.action_space || 'N/A';
    document.getElementById('observation-type').textContent = config.observation_type || 'N/A';
    document.getElementById('model-name').textContent = config.display_model_name || config.model_name || 'N/A';
    document.getElementById('max-steps').textContent = config.max_steps || 'N/A';

    // AWS instance type - check in model_args or directly in config
    const instanceType = (config.model_args && config.model_args.aws_instance_type) ||
        config.aws_instance_type || 'N/A';
    document.getElementById('aws-instance-type').textContent = instanceType;

    // --rag_policy, --rag_judge, --policy_only, --policy_judge, --rwom, --add_fail_done: Yes = green (flag + value), No = red (flag + value)
    const modelArgs = config.model_args || {};
    const setFlagDisplay = (elId, value) => {
        const el = document.getElementById(elId);
        if (!el) return;
        const row = el.closest('.config-item');
        if (value === true) {
            el.textContent = 'Yes';
            el.classList.remove('config-value-no');
            if (row) { row.classList.add('config-flag-yes'); row.classList.remove('config-flag-no'); }
        } else if (value === false) {
            el.textContent = 'No';
            el.classList.add('config-value-no');
            if (row) { row.classList.add('config-flag-no'); row.classList.remove('config-flag-yes'); }
        } else {
            el.textContent = '—';
            el.classList.remove('config-value-no');
            if (row) { row.classList.remove('config-flag-yes', 'config-flag-no'); }
        }
    };
    setFlagDisplay('config-rag-policy', modelArgs.rag_policy);
    setFlagDisplay('config-rag-judge', modelArgs.rag_judge ?? modelArgs.rag);
    setFlagDisplay('config-policy-only', modelArgs.policy_only ?? modelArgs.vannila ?? modelArgs.vanilla);
    setFlagDisplay('config-policy-judge', modelArgs.policy_judge ?? modelArgs.judge);
    setFlagDisplay('config-rwom', modelArgs.rwom);
    setFlagDisplay('config-add-fail-done', modelArgs.add_fail_done);
    setFlagDisplay('config-gt-rollout', modelArgs.gt_rollout);
    // --num_envs is intentionally not displayed in the UI.

    if (modelArgs && Object.keys(modelArgs).length > 0) {
        _renderAggregateConfigFlags(
            modelArgs,
            {},
            {
                runIsActive: config && config.is_running === true,
                fetchLiveStats: config && config.is_running === true,
            }
        );
    }

    // Display vLLM server commands if present
    const vllmCmds = modelArgs.vllm_server_commands;
    const vllmContainer = document.getElementById('vllm-server-commands');
    if (vllmContainer && vllmCmds && typeof vllmCmds === 'object' && Object.keys(vllmCmds).length > 0) {
        let vllmHtml = `
            <div class="config-collapsible">
                <div class="config-collapsible-header" onclick="toggleVllmCommands()">
                    <i class="fas fa-chevron-right" id="vllm-cmds-chevron"></i>
                    <span>vLLM Servers (${Object.keys(vllmCmds).length})</span>
                </div>
                <div class="config-collapsible-content" id="vllm-cmds-content">`;
        Object.entries(vllmCmds).forEach(([label, cmd]) => {
            vllmHtml += `
                <div class="config-item" style="flex-direction:column;align-items:flex-start;">
                    <span class="config-label" style="margin-bottom:2px;">${label}:</span>
                    <code style="font-size:11px;word-break:break-all;white-space:pre-wrap;color:#e0e0e0;background:#1a1a2e;padding:4px 6px;border-radius:3px;display:block;max-height:80px;overflow:auto;">${cmd}</code>
                </div>`;
        });
        vllmHtml += `
                </div>
            </div>`;
        vllmContainer.innerHTML = vllmHtml;
        vllmContainer.style.display = 'block';
    } else if (vllmContainer) {
        vllmContainer.style.display = 'none';
    }

    // Display additional model args from args.json (excluding main config params)
    const modelArgsElement = document.getElementById('model-args');
    if (config.model_args && Object.keys(config.model_args).length > 0) {
        // Skip the main config parameters that are already displayed (including mode flags).
        const skipKeys = ['action_space', 'observation_type', 'model_name', 'max_steps', 'aws_instance_type', 'rag_policy', 'rag_judge', 'policy_only', 'policy_judge', 'rwom', 'add_fail_done', 'gt_rollout', 'num_envs', 'rag', 'vannila', 'vanilla', 'judge', 'vllm_server_commands', 'vllm_server_configs'];
        const additionalArgs = Object.entries(config.model_args).filter(([key]) => !skipKeys.includes(key));

        if (additionalArgs.length > 0) {
            let argsHtml = `
                <div class="config-collapsible">
                    <div class="config-collapsible-header" onclick="toggleConfigArgs()">
                        <i class="fas fa-chevron-right" id="config-args-chevron"></i>
                        <span>Additional Parameters (${additionalArgs.length})</span>
                    </div>
                    <div class="config-collapsible-content" id="config-args-content">`;

            additionalArgs.forEach(([key, value]) => {
                argsHtml += `
                    <div class="config-item">
                        <span class="config-label">${key}:</span>
                        <span class="config-value">${JSON.stringify(value)}</span>
                    </div>`;
            });

            argsHtml += `
                    </div>
                </div>`;

            modelArgsElement.innerHTML = argsHtml;
            modelArgsElement.style.display = 'block';
        } else {
            modelArgsElement.style.display = 'none';
        }
    } else {
        modelArgsElement.style.display = 'none';
    }
}

function displayConfigError() {
    const configValues = document.querySelectorAll('.config-value');
    configValues.forEach(element => {
        element.textContent = 'Error loading';
        element.style.color = '#dc3545';
    });
}

function toggleChevronSection(contentId, chevronId) {
    const content = document.getElementById(contentId);
    const chevron = document.getElementById(chevronId);
    if (!content || !chevron) return;
    if (content.style.display === 'none' || !content.style.display) {
        content.style.display = 'block';
        chevron.classList.remove('fa-chevron-right');
        chevron.classList.add('fa-chevron-down');
    } else {
        content.style.display = 'none';
        chevron.classList.remove('fa-chevron-down');
        chevron.classList.add('fa-chevron-right');
    }
}

function toggleVllmCommands() {
    toggleChevronSection('vllm-cmds-content', 'vllm-cmds-chevron');
}

function toggleConfigArgs() {
    toggleChevronSection('config-args-content', 'config-args-chevron');
}

function clearCacheAndRefresh() {
    if (!confirm('Clearing the cache will cause slower loading temporarily as data needs to be reloaded. Continue?')) {
        return;
    }

    const button = document.getElementById('clear-cache-btn');
    const originalText = button.innerHTML;

    // Show loading state
    button.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Clearing...';
    button.disabled = true;

    // Build URL with current configuration parameters
    const clearCacheUrl = buildAPIURL('/api/clear-cache');

    fetch(clearCacheUrl, {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
        }
    })
        .then(response => response.json())
        .then(data => {
            console.log('Cache cleared:', data.message);
            // Refresh the page after clearing cache
            window.location.reload();
        })
        .catch(error => {
            console.error('Error clearing cache:', error);
            alert('Failed to clear cache. Please try again.');

            // Restore button state
            button.innerHTML = originalText;
            button.disabled = false;
        });
}
