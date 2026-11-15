function refreshPage() {
    // In-place data refresh — no full page reload needed.
    // Backend caches (TTL-based) serve warm data most of the time.
    fetchTasks({ forceRefresh: true });
    fetchRunningTime({ forceRefresh: true });
    fetchAvailableRuns({
        includeSummary: true,
        summaryRunIds: getFastRunSummaryRunIds(),
    });
    fetchActiveRuns({ forceRefresh: false });
    fetchFlagSummary().then(() => _updateFlagFilterGraying());
    fetchRunArgs();
}

function refreshRunListStatus() {
    if (!isConfigComplete(getActiveConfigurationSelection())) return;
    fetchAvailableRuns({
        includeSummary: true,
        summaryRunIds: getFastRunSummaryRunIds(),
    });
}

function fetchTasks(options = {}) {
    const requestSeq = ++tasksFetchRequestSeq;
    const requestConfig = getTaskFetchRequestConfig();
    let tasksUrl = buildAPIURL('/api/tasks/brief', requestConfig);
    if (options.forceRefresh === true) {
        tasksUrl = appendAPIParam(tasksUrl, 'force_refresh', '1');
    }
    return fetch(tasksUrl)
        .then(response => response.json())
        .then(data => {
            if (isStaleTaskResponse(requestSeq, requestConfig)) {
                return data;
            }
            allTaskData = data;
            categoryStats = calculateCategoryStats(data);
            renderTasks(data);
            updateStatistics(data);
            return data;
        })
        .catch(error => console.error('Error fetching tasks:', error));
}

function _setVllmLoadingState() {
    for (const label of ['policy', 'grounding', 'judge']) {
        const summaryEl = document.getElementById(`vllm-summary-${label}`);
        if (summaryEl) {
            summaryEl.innerHTML = '<span style="color:#555;font-size:10px;">loading…</span>';
        }
        const detailEl = document.getElementById(`vllm-engine-stats-agg-${label}`);
        if (detailEl) {
            detailEl.innerHTML = '<div style="font-size: 10px; color: #555; margin-top: 2px;">loading…</div>';
        }
    }
}

function _resetAggregateDerivedConfigRows() {
    const hostInfoEl = document.getElementById('agg-host-info');
    const numEnvsEl = document.getElementById('agg-num-envs');

    if (hostInfoEl) hostInfoEl.innerHTML = '';
    if (numEnvsEl) {
        delete numEnvsEl.dataset.fromAggregate;
        numEnvsEl.innerHTML = '';
    }
}

function _resetAggregateSinceResumeDefault() {
    window._aggSessionStartEpoch = null;
    window._aggSinceResumeActive = true;
}

function _renderAggregateConfigFlags(args, aggregateData = {}, options = {}) {
    const aggConfigFlagsEl = document.getElementById('agg-config-flags');
    if (!aggConfigFlagsEl) return;

    try {
        const fmt = (v) => (v === true ? 'Yes' : v === false ? 'No' : 'N/A');
        const colorFor = (v) => (v === 'Yes' ? '#2e7d32' : v === 'No' ? '#c62828' : '#666');
        const flagAndValue = (label, v) => {
            const color = colorFor(v);
            return `<span style="color: ${color}">${label}:</span> <span style="color: ${color}">${v}</span>`;
        };
        const ragPolicy = fmt(args.rag_policy);
        const ragJudge = fmt(args.rag_judge ?? args.rag);
        const policyOnly = fmt(args.policy_only ?? args.vannila ?? args.vanilla);
        const policyJudge = fmt(args.policy_judge ?? args.judge);
        const rwom = fmt(args.rwom);
        const addFailDone = fmt(args.add_fail_done);
        const gtRollout = fmt(args.gt_rollout);
        const rolloutHorizon = args.rollout_horizon ?? args.rollout_steps;
        const rolloutHorizonDisplay = (
            rolloutHorizon != null && rolloutHorizon !== ''
        ) ? String(rolloutHorizon) : 'N/A';
        const numEnvs = args.num_envs != null ? String(args.num_envs) : 'N/A';

        const activeVms = aggregateData.active_vm_count != null ? aggregateData.active_vm_count : null;
        const runIsActive = options.runIsActive ?? (activeVms != null ? activeVms > 0 : !!(currentConfig && currentConfig.is_running));
        const activeWorkerVms = aggregateData.active_worker_vm_count;
        const deferredVms = aggregateData.deferred_vm_count;
        // Store latest session start for vLLM stats filtering
        if (aggregateData.latest_session_start_epoch) {
            window._vllmSessionSince = aggregateData.latest_session_start_epoch;
        }
        const byHost = aggregateData.active_vm_by_host || {};
        const hostParts = Object.entries(byHost)
            .sort((a, b) => b[1] - a[1])
            .map(([h, c]) => `${h}:${c}`)
            .join(', ');
        const autoscaler = aggregateData.autoscaler || {};
        const maxActiveWorkers = autoscaler.max_active_workers;
        const autoscaleWait = autoscaler.avg_wait;
        const autoscaleWaitDisplay = autoscaleWait ?? '?';
        const phaseCounts = aggregateData.worker_phase_counts || {};
        const providerCounts = aggregateData.worker_provider_counts || {};
        const providerParts = Object.entries(providerCounts)
            .filter(([, c]) => c > 0)
            .sort((a, b) => b[1] - a[1])
            .map(([p, c]) => `${p}:${c}`)
            .join(', ');
        let numEnvsDisplay;
        if (activeVms != null) {
            let vmLabel = `<span style="color: #4caf50">${activeVms}</span>`;
            const preparing = phaseCounts.preparing || 0;
            const stepping = phaseCounts.stepping || 0;
            const evaluating = phaseCounts.evaluating || 0;
            if (preparing > 0 || stepping > 0 || evaluating > 0) {
                const parts = [];
                if (preparing > 0) parts.push(`${preparing} preparing`);
                if (stepping > 0) parts.push(`${stepping} stepping`);
                if (evaluating > 0) parts.push(`${evaluating} evaluating`);
                const postTaskVms = (deferredVms || 0);
                if (postTaskVms > 0) parts.push(`${postTaskVms} post-task`);
                if (providerParts) parts.push(providerParts);
                vmLabel += ` <span style="color: #888; font-size: 0.9em">(${parts.join(', ')})</span>`;
            } else if (activeWorkerVms != null && activeVms > 0) {
                const runningVms = activeWorkerVms || 0;
                const postTaskVms = (deferredVms || 0);
                let detail = `${runningVms} running${postTaskVms > 0 ? `, ${postTaskVms} post-task` : ''}`;
                if (providerParts) detail += `, ${providerParts}`;
                vmLabel += ` <span style="color: #888; font-size: 0.9em">(${detail})</span>`;
            } else if (providerParts) {
                vmLabel += ` <span style="color: #888; font-size: 0.9em">(${providerParts})</span>`;
            }
            let envLine = `${vmLabel} / ${numEnvs} active VMs`;
            if (hostParts) envLine += ` <span style="color: #888; font-size: 0.9em">(${hostParts})</span>`;
            if (maxActiveWorkers != null && maxActiveWorkers < parseInt(numEnvs, 10)) {
                envLine += ` <span class="autoscaler-throttle-link" style="color: #d9534f; font-size: 0.9em; cursor: pointer; text-decoration: underline dotted;" title="Average queued vLLM requests across recent fresh engine-stat samples; click to view autoscaler history">⚡ throttled to ${maxActiveWorkers} (vLLM queue avg: ${autoscaleWaitDisplay} reqs)</span>`;
            }
            numEnvsDisplay = envLine;
        } else if (runIsActive) {
            numEnvsDisplay = `<span style="color: #888">checking active VMs...</span> / ${numEnvs} active VMs`;
        } else {
            numEnvsDisplay = numEnvs;
        }

        const vllmCmds = args.vllm_server_commands || {};
        const vllmCfgs = args.vllm_server_configs || {};
        const policyPort = (args.vllm_planner_base_url || '').match(/:(\d+)/)?.[1] || '8002';
        function _vllmSummaryStr(service, port) {
            const cfg = vllmCfgs[`${service} (port ${port})`];
            if (cfg) {
                const parts = [];
                if (cfg.max_num_seqs) parts.push(`batch=${cfg.max_num_seqs}`);
                if (cfg.max_model_len) parts.push(`len=${cfg.max_model_len}`);
                const extra = cfg.extra_args || '';
                const kvM = extra.match(/--kv-cache-memory-bytes\s+(\d+)/);
                if (kvM) parts.push(`kv=${(parseInt(kvM[1], 10) / (1024 * 1024 * 1024)).toFixed(0)}G`);
                const mmM = extra.match(/--mm-processor-cache-gb\s+(\d+)/);
                if (mmM) parts.push(`mm=${mmM[1]}G`);
                const blM = extra.match(/--max-num-batched-tokens\s+(\d+)/);
                if (blM) parts.push(`bl=${blM[1]}`);
                return parts.length > 0 ? parts.join(' ') : '';
            }
            const old = vllmCmds[`${service} (port ${port})`] || '';
            return old.replace(/\n?\s*launch cmd:.*$/i, '').replace(/,?\s*vllm=[\d.]+/, '').replace(/[()]/g, '').trim() || '';
        }

        const groundingPort = '8001';
        const policyModel = _vllmSummaryStr('policy', policyPort);
        const groundingModel = _vllmSummaryStr('grounding', groundingPort);
        const judgeUrl = args.vllm_judge_base_url || '';
        const judgePortMatch = judgeUrl.match(/:(\d+)/);
        const judgePort = judgePortMatch ? judgePortMatch[1] : null;
        const judgeModel = judgePort ? _vllmSummaryStr('judge', judgePort) : '';

        const defaultVllmHost = args.vllm_server_host || args.current_server || '';
        const _getHost = (service, port) =>
            (vllmCfgs[`${service} (port ${port})`] && vllmCfgs[`${service} (port ${port})`].hostname) || defaultVllmHost;
        const policyHost = _getHost('policy', policyPort);
        const groundingHost = _getHost('grounding', groundingPort);
        const judgeHost = judgePort ? _getHost('judge', judgePort) : '';
        const _hostTag = (h) => h ? `<span style="color:#555; font-size:10px;">@${h}</span>` : '';

        // vLLM may be reached via an SSH tunnel whose local port differs from the
        // server's real port; the captured config carries the real port. Fetch
        // engine stats by the real port so {host}_{port}.log resolves on disk.
        const _statsPort = (service, urlPort) => {
            const cfg = vllmCfgs[`${service} (port ${urlPort})`];
            return (cfg && cfg.port) ? String(cfg.port) : urlPort;
        };
        const policyStatsPort = _statsPort('policy', policyPort);
        const groundingStatsPort = _statsPort('grounding', groundingPort);
        const judgeStatsPort = judgePort ? _statsPort('judge', judgePort) : null;

        const hostInfo = aggregateData.monitor_host_info || {};
        const extraHostInfos = Array.isArray(aggregateData.extra_host_infos)
            ? aggregateData.extra_host_infos : [];
        const _shortHostLabel = (value) => {
            const s = String(value ?? '').trim();
            if (!s) return '';
            if (s.startsWith('[') && s.endsWith(']')) return s.slice(1, -1).trim();
            if (/^\d{1,3}(?:\.\d{1,3}){3}$/.test(s)) return s;
            if (s.includes(':') && /^[0-9a-fA-F:]+$/.test(s)) return s;
            return s.split('.', 1)[0];
        };
        const activeVmHostSet = new Set(
            Object.entries(byHost)
                .filter(([, count]) => Number(count) > 0)
                .map(([host]) => _shortHostLabel(host))
                .filter(Boolean)
        );
        const hasActiveVmHostFilter = activeVmHostSet.size > 0;
        const _hostInfoIsActiveVmHost = (hi, hostLabelOverride) => {
            if (!hasActiveVmHostFilter) return true;
            hi = hi || {};
            return [hostLabelOverride, hi.host, hi.hostname]
                .map(_shortHostLabel)
                .some((host) => host && activeVmHostSet.has(host));
        };
        const _fmtBytesGi = (b) => (b == null ? null : (b / (1024 ** 3)).toFixed(1) + 'G');
        const _hostInfoLine = (hi, hostLabelOverride) => {
            hi = hi || {};
            if (hi.pending) {
                const tag = hostLabelOverride ? `@${hostLabelOverride}` : '';
                return `<span style="color: #888">host${tag}: probing…</span><br>`;
            }
            const parts = [];
            if (hi.cpu_allocated != null) {
                let cpuPart = `${hi.cpu_allocated} cores`;
                const bits = [];
                if (hi.load1 != null) bits.push(`load ${hi.load1}`);
                if (hi.user_cpu_cores_used != null && hi.ram_user) {
                    const pct = hi.cpu_allocated > 0
                        ? (hi.user_cpu_cores_used / hi.cpu_allocated * 100).toFixed(1)
                        : null;
                    const cu = hi.user_cpu_cores_used.toFixed(1);
                    bits.push(pct != null
                        ? `${hi.ram_user} ${cu}/${hi.cpu_allocated} (${pct}%)`
                        : `${hi.ram_user} ${cu}`);
                }
                if (bits.length) cpuPart += ` (${bits.join(', ')})`;
                parts.push(cpuPart);
            }
            const ramUsed = _fmtBytesGi(hi.ram_used_bytes);
            const ramTotal = _fmtBytesGi(hi.ram_total_bytes);
            const ramHostAvailable = _fmtBytesGi(hi.ram_host_available_bytes);
            const ramHostTotal = _fmtBytesGi(hi.ram_host_total_bytes);
            const ramUser = hi.ram_user ? ` (${hi.ram_user})` : '';
            const ramCgroupEscaped = hi.ram_cgroup_escaped === true
                || hi.ram_total_source === 'slurm_unenforced';
            const ramSrc = hi.ram_total_source === 'slurm'
                ? ` slurm×${hi.ram_slurm_job_count || 1}`
                : '';
            if (ramCgroupEscaped && ramUsed != null) {
                let ramPctValue = null;
                if (hi.ram_host_total_bytes > 0) {
                    if (hi.ram_host_available_bytes != null) {
                        const hostUsedBytes = Math.max(
                            0,
                            hi.ram_host_total_bytes - hi.ram_host_available_bytes
                        );
                        ramPctValue = hostUsedBytes / hi.ram_host_total_bytes * 100;
                    } else {
                        ramPctValue = hi.ram_used_bytes / hi.ram_host_total_bytes * 100;
                    }
                }
                let hostMemPart = '';
                if (ramHostAvailable != null && ramHostTotal != null) {
                    hostMemPart = ` · host avail ${ramHostAvailable}/${ramHostTotal}`;
                } else if (ramHostAvailable != null) {
                    hostMemPart = ` · host avail ${ramHostAvailable}`;
                } else if (ramHostTotal != null) {
                    hostMemPart = ` · host total ${ramHostTotal}`;
                }
                const ramPart = `RAM${ramUser} ${ramUsed} used${hostMemPart}`;
                parts.push(ramPctValue != null && ramPctValue > 90
                    ? `<span style="color:#c00">${ramPart}</span>`
                    : ramPart);
            } else if (ramUsed != null && ramTotal != null) {
                const ramPctValue = hi.ram_total_bytes > 0
                    ? hi.ram_used_bytes / hi.ram_total_bytes * 100
                    : null;
                const ramPct = ramPctValue != null ? ramPctValue.toFixed(1) : null;
                const ramPart = ramPct != null
                    ? `RAM${ramUser} ${ramUsed}/${ramTotal}${ramSrc} (${ramPct}%)`
                    : `RAM${ramUser} ${ramUsed}/${ramTotal}${ramSrc}`;
                parts.push(ramPctValue != null && ramPctValue > 90
                    ? `<span style="color:#c00">${ramPart}</span>`
                    : ramPart);
            } else if (ramUsed != null) {
                parts.push(`RAM${ramUser} ${ramUsed}`);
            }
            // Prefer live I/O pressure (hottest block device's %util + r/w MB/s)
            // over static capacity. A saturated disk is the signal we care
            // about at runtime; "89% full" is a housekeeping concern shown
            // elsewhere. Falls back to capacity if the probe returned nothing.
            if (hi.io_hot_dev && hi.io_hot_util_pct != null) {
                const util = hi.io_hot_util_pct;
                const r = hi.io_hot_read_mbs ?? 0;
                const w = hi.io_hot_write_mbs ?? 0;
                // Color threshold: red if ≥ 90, orange if ≥ 50, default otherwise
                const color = util >= 90 ? '#c00'
                            : util >= 50 ? '#d80'
                            : '#555';
                parts.push(
                    `<span style="color:${color}">io ${hi.io_hot_dev} ` +
                    `${util.toFixed(1)}% (r ${r.toFixed(1)} w ${w.toFixed(1)} MB/s)</span>`
                );
            } else {
                const diskUsed = _fmtBytesGi(hi.disk_used_bytes);
                const diskTotal = _fmtBytesGi(hi.disk_total_bytes);
                if (diskUsed != null && diskTotal != null) {
                    const pct = hi.disk_total_bytes > 0
                        ? (hi.disk_used_bytes / hi.disk_total_bytes * 100).toFixed(1)
                        : null;
                    parts.push(pct != null ? `disk ${diskUsed}/${diskTotal} (${pct}%)` : `disk ${diskUsed}/${diskTotal}`);
                }
            }
            if (parts.length === 0) return '';
            const hostLabel = hostLabelOverride || hi.hostname || '';
            const hostTag = hostLabel ? `@${hostLabel}` : '';
            const staleTag = hi.stale_age_s != null
                ? ` <span style="color:#b80; font-size:10px;">(stale ${Math.round(hi.stale_age_s)}s)</span>`
                : '';
            return `<span style="color: #555">host${hostTag}:</span> <span style="color: #555">${parts.join(', ')}</span>${staleTag}<br>`;
        };

        const hostInfoEntries = [[hostInfo, null]]
            .concat(extraHostInfos.map(hi => [hi, hi.host]));
        const hostLinesHtml = hostInfoEntries
            .filter(([hi, hostLabel]) => _hostInfoIsActiveVmHost(hi, hostLabel))
            .map(([hi, hostLabel]) => _hostInfoLine(hi, hostLabel))
            .join('');

        // Split into independent sub-regions so Path A (aggregate data) and Path B
        // (config args only) don't clobber each other — critical for the vLLM
        // summary spans, which only repopulate after an async fetch.
        const hasAggregate = aggregateData && Object.keys(aggregateData).length > 0;

        const flagParts = [
            flagAndValue('--rag_policy', ragPolicy),
            flagAndValue('--rag_judge', ragJudge),
            flagAndValue('--policy_only', policyOnly),
            flagAndValue('--policy_judge', policyJudge),
            flagAndValue('--rwom', rwom),
            flagAndValue('--add_fail_done', addFailDone),
            flagAndValue('--gt_rollout', gtRollout),
        ];
        if (args.gt_rollout === true || args.rwom === true) {
            flagParts.push(flagAndValue('--rollout_horizon', rolloutHorizonDisplay));
        }
        const flagRowHtml = flagParts.join('   ');
        const numEnvsHtml = `<span style="color: #555">--num_envs:</span> <span style="color: #555">${numEnvsDisplay}</span>`;

        const flagRowEl = document.getElementById('agg-flag-row');
        const hostInfoEl = document.getElementById('agg-host-info');
        const numEnvsEl = document.getElementById('agg-num-envs');
        const vllmRowsEl = document.getElementById('agg-vllm-rows');

        if (flagRowEl) flagRowEl.innerHTML = flagRowHtml;

        // Host info is aggregate-only. Path B (empty aggregateData) must not
        // clear it, or the host lines disappear when /api/config re-fires.
        if (hasAggregate && options.renderHostInfo !== false && hostInfoEl) {
            hostInfoEl.innerHTML = hostLinesHtml;
        }

        // num_envs: aggregate wins over bare. Don't downgrade aggregate output
        // back to the bare number if Path B runs after Path A.
        if (numEnvsEl) {
            if (hasAggregate) {
                numEnvsEl.innerHTML = numEnvsHtml;
                numEnvsEl.dataset.fromAggregate = '1';
            } else if (!numEnvsEl.dataset.fromAggregate) {
                numEnvsEl.innerHTML = numEnvsHtml;
            }
        }

        // vLLM rows: rewrite only when the server signature changes. This
        // preserves the #vllm-summary-* span nodes across aggregate refreshes
        // so the "| N run, M wait, ... KV, ... prefix, ... MM" suffix stays put.
        const vllmSig = JSON.stringify({
            policyPort, groundingPort, judgePort,
            policyModel, groundingModel, judgeModel,
            policyHost, groundingHost, judgeHost,
        });
        if (vllmRowsEl && vllmRowsEl.dataset.sig !== vllmSig) {
            vllmRowsEl.innerHTML = `<div style="margin-top: 2px;">
            <div style="font-size: 11px; color: #777; cursor: pointer; user-select: none; margin-bottom: 1px; white-space: nowrap;" onclick="var d=document.getElementById('vllm-detail-policy'); d.style.display=d.style.display==='none'?'block':'none'; this.querySelector('.chevron').textContent=d.style.display==='none'?'▶':'▼';">
                <span class="chevron" style="font-size: 9px;">▶</span> policy${_hostTag(policyHost)} <code style="color:#666; font-size:10px;">${policyModel}</code> <span id="vllm-summary-policy" style="color: #aaa; font-family: monospace; font-size: 10.5px;"></span>
            </div>
            <div id="vllm-detail-policy" style="display: none; margin-left: 16px;">
                <div id="vllm-engine-stats-agg-policy"></div>
            </div>
            <div style="font-size: 11px; color: #777; cursor: pointer; user-select: none; margin-bottom: 1px; white-space: nowrap;" onclick="var d=document.getElementById('vllm-detail-grounding'); d.style.display=d.style.display==='none'?'block':'none'; this.querySelector('.chevron').textContent=d.style.display==='none'?'▶':'▼';">
                <span class="chevron" style="font-size: 9px;">▶</span> grounding${_hostTag(groundingHost)} <code style="color:#666; font-size:10px;">${groundingModel}</code> <span id="vllm-summary-grounding" style="color: #aaa; font-family: monospace; font-size: 10.5px;"></span>
            </div>
            <div id="vllm-detail-grounding" style="display: none; margin-left: 16px;">
                <div id="vllm-engine-stats-agg-grounding"></div>
            </div>
            ${judgePort ? `<div style="font-size: 11px; color: #777; cursor: pointer; user-select: none; margin-bottom: 1px; white-space: nowrap;" onclick="var d=document.getElementById('vllm-detail-judge'); d.style.display=d.style.display==='none'?'block':'none'; this.querySelector('.chevron').textContent=d.style.display==='none'?'▶':'▼';">
                <span class="chevron" style="font-size: 9px;">▶</span> judge${_hostTag(judgeHost)} <code style="color:#666; font-size:10px;">${judgeModel}</code> <span id="vllm-summary-judge" style="color: #aaa; font-family: monospace; font-size: 10.5px;"></span>
            </div>
            <div id="vllm-detail-judge" style="display: none; margin-left: 16px;">
                <div id="vllm-engine-stats-agg-judge"></div>
            </div>` : ''}
        </div>`;
            vllmRowsEl.dataset.sig = vllmSig;
        }

        window._vllmPolicyPort = policyStatsPort;
        window._vllmGroundingPort = groundingStatsPort;
        window._vllmJudgePort = judgeStatsPort || null;
        window._vllmPolicyHost = policyHost;
        window._vllmGroundingHost = groundingHost;
        window._vllmJudgeHost = judgeHost;
        window._vllmHost = defaultVllmHost;
        window._vllmServer = args.current_server || '';

        window._vllmRunIsActive = runIsActive;

        const policyData = window._vllmLastPolicy || {lines: []};
        const groundingData = window._vllmLastGrounding || {lines: []};
        const judgeData = window._vllmLastJudge || {lines: []};
        const policyLoaded = !!(policyData.lines && policyData.lines.length > 0);
        const groundingLoaded = !!(groundingData.lines && groundingData.lines.length > 0);
        const judgeLoaded = !!(judgeData.lines && judgeData.lines.length > 0);
        const needsFetch = runIsActive && options.fetchLiveStats === true && (
            !policyLoaded || !groundingLoaded || (judgePort && !judgeLoaded)
        );

        if (needsFetch) {
            _setVllmLoadingState();
            _fetchVllmEngineStats();
        } else if (!runIsActive && !policyLoaded && !groundingLoaded) {
            // Inactive run: try to load saved vLLM stats snapshot
            _fetchSavedVllmStats();
        } else {
            _renderVllmStats('vllm-engine-stats-agg-policy', 'policy', policyData);
            _renderVllmStats('vllm-engine-stats-agg-grounding', 'grounding', groundingData);
            if (judgePort) {
                _renderVllmStats('vllm-engine-stats-agg-judge', 'judge', judgeData);
            }
            _updateVllmSummary();
        }
        // Bind click handler for autoscaler history
        const throttleLink = document.querySelector('.autoscaler-throttle-link');
        if (throttleLink) {
            throttleLink.addEventListener('click', _showAutoscalerHistory);
        }
    } catch (e) {
        console.error('Error displaying config flags:', e);
        aggConfigFlagsEl.innerHTML = '--rag_policy: <span style="color: #666;">N/A</span>   --rag_judge: <span style="color: #666;">N/A</span>   --policy_only: <span style="color: #666;">N/A</span>   --policy_judge: <span style="color: #666;">N/A</span>   --rwom: <span style="color: #666;">N/A</span>   --add_fail_done: <span style="color: #666;">N/A</span>   --gt_rollout: <span style="color: #666;">N/A</span>';
    }
}

function _showAutoscalerHistory() {
    const url = buildAPIURL('/api/autoscaler-history');
    fetch(url)
        .then(r => r.json())
        .then(data => {
            const events = data.events || [];
            let html = '<!DOCTYPE html><html><head><title>Autoscaler History</title>';
            html += '<style>body{background:#1e1e2e;color:#ccc;font-family:monospace;font-size:13px;padding:20px;margin:0;}';
            html += 'h3{color:#e0e0e0;margin:0 0 12px 0;}';
            html += 'table{width:100%;border-collapse:collapse;}';
            html += 'th{text-align:left;padding:6px 8px;border-bottom:1px solid #555;color:#aaa;}';
            html += 'td{padding:6px 8px;border-bottom:1px solid #333;}';
            html += '.center{text-align:center;}';
            html += '.decrease{color:#d9534f;font-weight:bold;}';
            html += '.increase{color:#5cb85c;font-weight:bold;}';
            html += '.dim{color:#888;}.dimmer{color:#666;}</style></head><body>';
            html += '<h3>Autoscaler History</h3>';
            if (events.length === 0) {
                html += '<p style="color:#888;">No scale events recorded yet.</p>';
            } else {
                html += '<table><tr><th>Time</th><th class="center">Action</th><th class="center">Workers</th><th class="center">Avg Wait</th><th class="center">Recent Waits</th><th class="center">Active</th><th class="center">Backlog</th></tr>';
                events.forEach(ev => {
                    const time = ev.ts ? new Date(ev.ts * 1000).toLocaleTimeString() : '?';
                    const cls = ev.action === 'decrease' ? 'decrease' : 'increase';
                    const arrow = ev.action === 'decrease' ? '\u2193' : '\u2191';
                    html += `<tr>`;
                    html += `<td>${time}</td>`;
                    html += `<td class="center ${cls}">${arrow} ${ev.action}</td>`;
                    html += `<td class="center">${ev.old_max} \u2192 ${ev.new_max} <span class="dimmer">/ ${ev.hard_limit}</span></td>`;
                    html += `<td class="center">${ev.avg_wait}</td>`;
                    html += `<td class="center dim">[${(ev.recent_waits || []).join(', ')}]</td>`;
                    html += `<td class="center">${ev.active_workers ?? '?'}</td>`;
                    html += `<td class="center">${ev.has_backlog ? 'yes' : 'no'}</td>`;
                    html += '</tr>';
                });
                html += '</table>';
            }
            html += '</body></html>';
            const win = window.open('', '_blank');
            win.document.write(html);
            win.document.close();
        })
        .catch(err => console.error('Failed to fetch autoscaler history:', err));
}

function _initPromptLogLink() {
    const link = document.getElementById('agg-prompt-log-link');
    const compSpan = document.getElementById('agg-prompt-components');
    if (!link || !compSpan) return;
    if (!currentRunId) {
        link.style.display = 'none';
        return;
    }
    // Fetch available components and render individual links
    fetch(`/api/worker-prompt-components?run_id=${encodeURIComponent(currentRunId)}`)
        .then(r => r.json())
        .then(data => {
            if (!data.components || data.components.length === 0) {
                link.style.display = 'none';
                return;
            }
            link.style.display = '';
            const LABELS = {
                policy: 'Policy',
                judge: 'Judge',
                gt_judge: 'GT Judge',
                gt_horizon_policy: 'Rollout Policy',
                grounding: 'Grounding',
                rwom_rollout: 'Rollout',
                rwom_judge: 'R-WoM Judge',
            };
            compSpan.innerHTML = data.components.map(c => {
                const label = c.label || LABELS[c.name] || c.name;
                return `<a href="#" class="prompt-comp-link" data-component="${c.name}" `
                    + `style="color:#7af;text-decoration:underline dotted;cursor:pointer;margin-right:8px;" `
                    + `title="${c.count} section(s)">${label}</a>`;
            }).join('');
            // Attach click handlers
            compSpan.querySelectorAll('.prompt-comp-link').forEach(a => {
                a.addEventListener('click', (e) => {
                    e.preventDefault();
                    const comp = a.getAttribute('data-component');
                    _showPromptLogComponent(comp);
                });
            });
        })
        .catch(err => {
            console.error('Failed to fetch prompt components:', err);
            link.style.display = 'none';
        });
}

function _showPromptLogComponent(component) {
    if (!currentRunId) return;
    const url = buildAPIURL('/api/worker-prompt-log');
    const sep = url.includes('?') ? '&' : '?';
    const fullUrl = `${url}${sep}component=${encodeURIComponent(component)}`;
    window.open(fullUrl, '_blank');
}

function _escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
}
