function fetchActiveVmStatus() {
    return fetch(buildAPIURL('/api/active-vms'))
        .then(response => response.json())
        .then(data => {
            const args = (data && data.model_args && Object.keys(data.model_args).length)
                ? data.model_args
                : ((currentConfig && currentConfig.model_args) ? currentConfig.model_args : {});
            _renderAggregateConfigFlags(
                args,
                data || {},
                {
                    runIsActive: data && data.active_vm_count != null
                        ? data.active_vm_count > 0
                        : !!(currentConfig && currentConfig.is_running),
                    fetchLiveStats: true,
                    renderHostInfo: false,
                }
            );
            return data;
        })
        .catch(error => {
            console.error('Error fetching active VM status:', error);
            return null;
        });
}

function fetchRunningTime(options = {}) {
    const forceRefresh = options.forceRefresh === true;
    const aggWallEl = document.getElementById('agg-wall-time');
    const aggLlmEl = document.getElementById('agg-llm-time');
    const aggAvgProposedActionsEl = document.getElementById('agg-avg-proposed-actions');
    const aggAvgSetupTimeEl = document.getElementById('agg-avg-setup-time');
    const aggAvgPostTaskTimeEl = document.getElementById('agg-avg-post-task-time');
    const aggTotalTokensEl = document.getElementById('agg-total-tokens');
    const aggAvgGuestMemUsedEl = document.getElementById('agg-avg-guest-mem-used');
    const aggMaxGuestMemUsedEl = document.getElementById('agg-max-guest-mem-used');
    const aggAvgLlmTimePerStepEl = document.getElementById('agg-avg-llm-time-per-step');
    const aggAvgPolicyTimePerStepEl = document.getElementById('agg-avg-policy-time-per-step');
    const aggAvgJudgeTimePerStepEl = document.getElementById('agg-avg-judge-time-per-step');
    const aggAvgGroundingTimePerStepEl = document.getElementById('agg-avg-grounding-time-per-step');
    const aggAvgRetryTimePerStepEl = document.getElementById('agg-avg-retry-time-per-step');
    const aggAvgRolloutTimePerStepEl = document.getElementById('agg-avg-rollout-time-per-step');
    const aggAvgSettleTimePerStepEl = document.getElementById('agg-avg-settle-time-per-step');
    const aggSnapshotGateContainerEl = document.getElementById('agg-snapshot-gate-container');
    const aggAvgSnapshotGateWaitEl = document.getElementById('agg-avg-snapshot-gate-wait');
    const aggAvgRankerTimePerStepEl = document.getElementById('agg-avg-ranker-time-per-step');
    const aggAvgRetryRequestsPerTaskEl = document.getElementById('agg-avg-retry-requests-per-task');
    const aggAvgWallPerTaskEl = document.getElementById('agg-avg-wall-per-task');
    const aggRemainingTasksEl = document.getElementById('agg-remaining-tasks');
    const aggEtaEl = document.getElementById('agg-eta-remaining');
    const aggLlmInspectedTasksEl = document.getElementById('agg-llm-inspected-tasks');
    const aggLlmErrorCountsEl = document.getElementById('agg-llm-error-counts');
    const aggCurrentAwsInstancesEl = document.getElementById('agg-current-aws-instances');
    const aggGtRolloutMismatchStatesEl = document.getElementById('agg-gt-rollout-mismatch-states');

    // Active VM status is cheap; update it separately so --num_envs does not
    // wait for the heavier aggregate timing scan.
    fetchActiveVmStatus();

    // Base running time
    let runningTimeUrl = buildAPIURL('/api/running-time');
    if (forceRefresh) {
        runningTimeUrl = appendAPIParam(runningTimeUrl, 'force_refresh', '1');
    }
    fetch(runningTimeUrl)
        .then(response => response.json())
        .then(data => {
            const runningTimeEl = document.getElementById('running-time-display');
            const startTimeEl = document.getElementById('start-time-display');
            const runIdEl = document.getElementById('run-id-display');
            const hintEl = document.getElementById('switch-config-hint');
            const msgEl = document.getElementById('switch-config-message');
            const switchBtn = document.getElementById('switch-config-btn');

            if (data.running_time) {
                runningTimeEl.textContent = data.running_time;
                if (data.start_time) {
                    startTimeEl.textContent = data.message && data.message.includes('Run in progress')
                        ? data.message
                        : `(Started: ${data.start_time})`;
                } else {
                    startTimeEl.textContent = data.message || '';
                }
            } else {
                runningTimeEl.textContent = 'N/A';
                startTimeEl.textContent = data.message || '';
            }
            if (runIdEl) {
                if (data.run_id) {
                    const urlConfig = getConfigFromURL();
                    runIdEl.textContent = `Run ID (for --resume): ${data.run_id}` +
                        (urlConfig.no_googledrive ? ' — excluding Google Drive tasks' : '');
                    runIdEl.title = data.message || '';
                } else {
                    runIdEl.textContent = '';
                    runIdEl.title = '';
                }
            }
            // Show "Switch to correct config" when run exists under a different model
            if (hintEl && msgEl && switchBtn) {
                if (data.suggested_model_name) {
                    msgEl.textContent = data.message || '';
                    switchBtn.dataset.suggestedModel = data.suggested_model_name;
                    hintEl.style.display = 'block';
                    if (!switchBtn._boundSwitch) {
                        switchBtn._boundSwitch = true;
                        switchBtn.addEventListener('click', switchToSuggestedConfig);
                    }
                } else {
                    hintEl.style.display = 'none';
                }
            }
        })
        .catch(error => {
            console.error('Error fetching running time:', error);
            document.getElementById('running-time-display').textContent = 'Error';
            const hintEl = document.getElementById('switch-config-hint');
            if (hintEl) hintEl.style.display = 'none';
        });

    // Aggregate wall/LLM time
    if (window._aggSinceResumeActive === undefined) window._aggSinceResumeActive = true;
    const _aggSinceActive = window._aggSinceResumeActive !== false;
    const _aggSince = _aggSinceActive ? 'latest' : null;
    let _aggUrl = buildAPIURL('/api/running-time-aggregate');
    if (_aggSince) {
        _aggUrl = appendAPIParam(_aggUrl, 'since', _aggSince);
    }
    if (forceRefresh) {
        _aggUrl = appendAPIParam(_aggUrl, 'force_refresh', '1');
    }
    fetch(_aggUrl)
        .then(response => response.json())
        .then(data => {
            applyGtRolloutMismatchMode(!!(data && data.gt_rollout_run));
            if (aggGtRolloutMismatchStatesEl) {
                const isGtRollout = !!(data && data.gt_rollout_run);
                if (isGtRollout) {
                    const totalStates = Number(data.gt_rollout_total_states || 0);
                    const mismatchStates = Number(data.gt_rollout_mismatch_states || 0);
                    const percentValue = data.gt_rollout_mismatch_state_percent;
                    const percentText = totalStates > 0
                        ? `${Number(percentValue != null ? percentValue : (mismatchStates / totalStates) * 100).toFixed(2)}%`
                        : 'N/A';
                    aggGtRolloutMismatchStatesEl.textContent =
                        `GT rollout mismatches: ${mismatchStates.toLocaleString()} / ${totalStates.toLocaleString()} completed-task states (${percentText})`;
                    aggGtRolloutMismatchStatesEl.style.display = '';
                } else {
                    aggGtRolloutMismatchStatesEl.textContent = '';
                    aggGtRolloutMismatchStatesEl.style.display = 'none';
                }
            }
            // Env/LLM running time no longer shown (elements hidden in HTML)
            if (aggAvgProposedActionsEl) {
                const avgProposedText =
                    data && Object.prototype.hasOwnProperty.call(data, 'avg_proposed_actions') && data.avg_proposed_actions !== null
                        ? `Avg proposed actions: ${data.avg_proposed_actions}`
                        : 'Avg proposed actions: N/A';
                aggAvgProposedActionsEl.textContent = avgProposedText;
            }
            if (aggAvgSetupTimeEl) {
                const setupBreakdown = [];
                if (data && data.avg_setup_vm_reset_start) {
                    setupBreakdown.push(`avg VM reset/start: ${data.avg_setup_vm_reset_start}`);
                }
                if (data && data.avg_setup_task_setup) {
                    setupBreakdown.push(`avg task setup: ${data.avg_setup_task_setup}`);
                }
                const runnerPrep = data && (data.avg_setup_runner_prep || data.avg_setup_agent_prep);
                if (runnerPrep) {
                    setupBreakdown.push(`avg runner prep: ${runnerPrep}`);
                }
                const setupBreakdownText = setupBreakdown.length
                    ? ` [${setupBreakdown.join(', ')}]`
                    : '';
                const avgSetupText =
                    data && Object.prototype.hasOwnProperty.call(data, 'avg_setup_time') && data.avg_setup_time
                        ? `Avg setup time: ${data.avg_setup_time}${setupBreakdownText}`
                        : 'Avg setup time: N/A';
                aggAvgSetupTimeEl.textContent = avgSetupText;
            }
            if (aggAvgPostTaskTimeEl) {
                const postTaskBreakdown = [];
                if (data && data.avg_post_task_sleep) {
                    postTaskBreakdown.push(`avg sleep: ${data.avg_post_task_sleep}`);
                }
                if (data && data.avg_post_task_evaluate) {
                    postTaskBreakdown.push(`avg evaluate: ${data.avg_post_task_evaluate}`);
                }
                if (data && data.avg_post_task_recording) {
                    postTaskBreakdown.push(`avg recording: ${data.avg_post_task_recording}`);
                }
                const postTaskBreakdownText = postTaskBreakdown.length
                    ? ` [${postTaskBreakdown.join(', ')}]`
                    : '';
                const avgPostTaskText =
                    data && Object.prototype.hasOwnProperty.call(data, 'avg_post_task_time') && data.avg_post_task_time
                        ? `Avg post task time: ${data.avg_post_task_time}${postTaskBreakdownText}`
                        : 'Avg post task time: N/A';
                aggAvgPostTaskTimeEl.textContent = avgPostTaskText;
            }
            if (aggTotalTokensEl) {
                const totalTokensText =
                    data && Object.prototype.hasOwnProperty.call(data, 'total_llm_tokens') && data.total_llm_tokens !== null
                        ? `Total LLM tokens: ${data.total_llm_tokens.toLocaleString()}`
                        : 'Total LLM tokens: N/A';
                aggTotalTokensEl.textContent = totalTokensText;
            }
            if (aggAvgGuestMemUsedEl) {
                const v = data && data.avg_guest_mem_used_mb;
                aggAvgGuestMemUsedEl.textContent = v !== null && v !== undefined
                    ? `Avg VM used RAM: ${v} MB` : '';
            }
            if (aggMaxGuestMemUsedEl) {
                const v = data && data.max_guest_mem_used_mb;
                aggMaxGuestMemUsedEl.textContent = v !== null && v !== undefined
                    ? `Max VM used RAM: ${v} MB` : '';
            }
            if (aggAvgLlmTimePerStepEl) {
                const v = data && data.avg_llm_time_per_step;
                aggAvgLlmTimePerStepEl.textContent = v ? `Avg total LLM time per step: ${v}` : 'Avg total LLM time per step: N/A';
            }
            if (aggAvgPolicyTimePerStepEl) {
                const v = data && data.avg_policy_time_per_step;
                aggAvgPolicyTimePerStepEl.textContent = v ? `Avg policy time per step: ${v}` : 'Avg policy time per step: N/A';
            }
            if (aggAvgJudgeTimePerStepEl) {
                const v = data && data.avg_judge_time_per_step;
                aggAvgJudgeTimePerStepEl.textContent = v ? `Avg judge time per step: ${v}` : 'Avg judge time per step: N/A';
            }
            if (aggAvgGroundingTimePerStepEl) {
                const v = data && data.avg_grounding_time_per_step;
                aggAvgGroundingTimePerStepEl.textContent = v ? `Avg selected-action grounding time per step: ${v}` : 'Avg selected-action grounding time per step: N/A';
            }
            if (aggAvgRetryTimePerStepEl) {
                const retryTimes = data && data.avg_retry_time_per_step_by_phase;
                if (retryTimes) {
                    const policy = retryTimes.policy || '0s';
                    const grounding = retryTimes.grounding || '0s';
                    const judge = retryTimes.judge || '0s';
                    aggAvgRetryTimePerStepEl.textContent =
                        `Avg retries time / step [policy, grounding, judge]: [${policy}, ${grounding}, ${judge}]`;
                    aggAvgRetryTimePerStepEl.style.display = '';
                } else {
                    aggAvgRetryTimePerStepEl.textContent = '';
                    aggAvgRetryTimePerStepEl.style.display = 'none';
                }
            }
            if (aggAvgRolloutTimePerStepEl) {
                const v = data && data.avg_rollout_time_per_step;
                const isGtRollout = !!(data && data.gt_rollout_run);
                const isParallelRollout = !!(data && data.parallel_rollout_run);
                const label = isGtRollout ? 'Avg GT rollout time per step' : 'Avg rollout time per step';
                if (v) {
                    const sub = data && data.rollout_sub_breakdown;
                    if (sub) {
                        // Screenshot sub-breakdown: capture/encode/net (shown when data available)
                        const hasSsSub = sub.ss_capture_s > 0 || sub.ss_encode_s > 0 || sub.ss_net_s > 0;
                        const extraParts = [];
                        if ((sub.ss_pre_sleep_s || 0) > 0) extraParts.push(`pre=${sub.ss_pre_sleep_s}s`);
                        if ((sub.ss_retry_sleep_s || 0) > 0) extraParts.push(`retry=${sub.ss_retry_sleep_s}s`);
                        if ((sub.ss_failed_http_s || 0) > 0) extraParts.push(`failed_http=${sub.ss_failed_http_s}s`);
                        if ((sub.ss_fallback_s || 0) > 0) extraParts.push(`fb=${sub.ss_fallback_s}s`);
                        if ((sub.ss_attempts || 0) > 0) extraParts.push(`att=${sub.ss_attempts}`);
                        const extraStr = extraParts.length ? ' ' + extraParts.join(' ') : '';
                        const ssDetail = hasSsSub
                            ? `screenshot=${sub.screenshot_s}s(cap=${sub.ss_capture_s}s enc=${sub.ss_encode_s}s net=${sub.ss_net_s}s${extraStr})`
                            : `screenshot=${sub.screenshot_s}s${extraStr ? '(' + extraStr.trim() + ')' : ''}`;
                        const workerDetailParts = [
                            ['active_win', sub.active_window_s],
                            ['loading', sub.loading_tracker_s],
                            ['state_assert', sub.state_assert_s],
                            ['post_loadvm', sub.post_loadvm_s],
                            ['vlc_rect', sub.vlc_rect_s],
                        ].filter(([, value]) => (value || 0) > 0.05)
                            .map(([name, value]) => `${name}=${Number(value || 0).toFixed(1)}s`);
                        const state0Wait = Number(
                            sub.state0_wait_s ?? sub.state0_capture_s ?? 0
                        );
                        const state0Work = Number(sub.state0_capture_s || 0);
                        const state0Detail = state0Work > state0Wait + 0.05
                            ? `state0=${state0Wait.toFixed(1)}s(work=${state0Work.toFixed(1)}s)`
                            : `state0=${state0Wait.toFixed(1)}s`;
                        const refState0Bg = Number(sub.async_ref_state0_bg_s || 0);
                        const refState0Detail = refState0Bg > 0.05
                            ? `ref_ss=${sub.ref_screenshot_s}s(bg=${refState0Bg.toFixed(1)}s)`
                            : `ref_ss=${sub.ref_screenshot_s}s`;
                        const parts = [
                            ...((isParallelRollout && sub.breakdown_source === 'slowest_candidate') ? ['env=slowest'] : []),
                            `savevm=${sub.savevm_s}s`,
                            `pre_ground=${(sub.pre_grounding_s||0).toFixed(1)}s`,
                            refState0Detail,
                            `horizon_policy=${(sub.policy_s||0).toFixed(1)}s`,
                            `candidate_grounding=${sub.grounding_s}s`,
                            `eval=${(sub.eval_s||0).toFixed(1)}s`,
                            `action=${sub.action_exec_s}s`,
                            `settle=${sub.ui_settle_s}s`,
                            ssDetail,
                            state0Detail,
                            ...workerDetailParts,
                            `loadvm=${sub.loadvm_s}s`,
                            `recovery=${sub.recovery_s}s`,
                        ];
                        if (isParallelRollout) {
                            const splitBarrier = (sub.parallel_worker_barrier_s || 0) + (sub.parallel_rollout_barrier_s || 0);
                            const parallelParts = [
                                ['qemu_cmd', sub.parallel_qemu_cmd_s],
                                ['pause', sub.parallel_pause_main_s],
                                ['resume', sub.parallel_resume_main_s],
                                ['overlay', sub.parallel_overlay_s],
                                ['prewarm', sub.parallel_prewarm_s],
                                ['vmstate_copy', sub.parallel_vmstate_copy_s],
                                ['ports', sub.parallel_port_alloc_s],
                                ['launch', sub.parallel_vm_launch_s],
                                ['stop', sub.parallel_vm_stop_s],
                                ['cleanup', sub.parallel_cleanup_s],
                                ['finalize', sub.parallel_finalize_s],
                                ['worker_barrier', sub.parallel_worker_barrier_s],
                                ['rollout_barrier', sub.parallel_rollout_barrier_s],
                                ...(splitBarrier > 0.05 ? [] : [['barrier', sub.parallel_barrier_s]]),
                            ].filter(([, value]) => (value || 0) > 0.05)
                                .map(([name, value]) => `${name}=${Number(value || 0).toFixed(1)}s`);
                            parallelParts.push(`total=${(sub.parallel_overhead_s||0).toFixed(1)}s`);
                            parts.push(`parallel=[${parallelParts.join(' ')}]`);
                        }
                        aggAvgRolloutTimePerStepEl.textContent = `${label}: ${v} [${parts.join(' ')}]`;
                    } else {
                        aggAvgRolloutTimePerStepEl.textContent = `${label}: ${v}`;
                    }
                    aggAvgRolloutTimePerStepEl.style.display = '';
                } else if (isGtRollout) {
                    aggAvgRolloutTimePerStepEl.textContent = `${label}: N/A`;
                    aggAvgRolloutTimePerStepEl.style.display = '';
                } else {
                    aggAvgRolloutTimePerStepEl.style.display = 'none';
                }
            }
            if (aggAvgSettleTimePerStepEl) {
                // (Σmain + Σui_total) / (n_main_events + K*n_rollout_steps): avg per settle event.
                const settleS = data && data.avg_settle_time_per_step_seconds;
                if (settleS != null) {
                    aggAvgSettleTimePerStepEl.textContent = `Avg settle time per event: ${settleS}s`;
                    aggAvgSettleTimePerStepEl.style.display = '';
                } else {
                    aggAvgSettleTimePerStepEl.style.display = 'none';
                }
            }
            if (aggAvgSnapshotGateWaitEl) {
                const v = data && data.avg_snapshot_gate_wait;
                const waitCount = data && data.snapshot_gate_wait_count;
                const slotEventCount = data && data.snapshot_gate_slot_wait_event_count;
                const limitLabel = data && data.snapshot_gate_limit_label;
                if (v && waitCount > 0) {
                    const countLabel = waitCount === 1 ? '1 wait' : `${waitCount} waits`;
                    const gateLabel = limitLabel || 'per-host snapshot gate';
                    aggAvgSnapshotGateWaitEl.textContent =
                        `Avg snapshot gate wait when ${gateLabel} hit: ${v} [${countLabel}]`;
                    aggAvgSnapshotGateWaitEl.style.color = '#c0392b';
                    aggAvgSnapshotGateWaitEl.style.display = '';
                    if (aggSnapshotGateContainerEl) aggSnapshotGateContainerEl.style.display = '';
                } else if (slotEventCount > 0) {
                    const eventLabel = slotEventCount === 1 ? '1 event' : `${slotEventCount} events`;
                    const limitPart = limitLabel ? `, ${limitLabel}` : '';
                    aggAvgSnapshotGateWaitEl.textContent =
                        `Avg snapshot gate wait: 0s [${eventLabel}${limitPart}, no queueing]`;
                    aggAvgSnapshotGateWaitEl.style.color = '';
                    aggAvgSnapshotGateWaitEl.style.display = '';
                    if (aggSnapshotGateContainerEl) aggSnapshotGateContainerEl.style.display = '';
                } else {
                    aggAvgSnapshotGateWaitEl.style.display = 'none';
                    if (aggSnapshotGateContainerEl) aggSnapshotGateContainerEl.style.display = 'none';
                }
            }
            if (aggAvgRankerTimePerStepEl) {
                const v = data && data.avg_ranker_time_per_step;
                if (v) {
                    aggAvgRankerTimePerStepEl.textContent = `Avg ranker time per step: ${v}`;
                    aggAvgRankerTimePerStepEl.style.display = '';
                } else {
                    aggAvgRankerTimePerStepEl.style.display = 'none';
                }
            }
            if (aggAvgRetryRequestsPerTaskEl) {
                const v = data && (
                    data.avg_retry_requests_per_task ?? data.avg_retries_per_step
                );
                if (v != null) {
                    aggAvgRetryRequestsPerTaskEl.innerHTML = '';
                    const link = document.createElement('a');
                    link.href = buildAPIURL('/retry-errors');
                    link.target = '_blank';
                    link.textContent = `Avg retry requests per task: ${v}`;
                    link.style.color = 'inherit';
                    link.style.textDecoration = 'underline dotted';
                    link.title = 'Click to view all retry errors in a new tab';
                    aggAvgRetryRequestsPerTaskEl.appendChild(link);
                } else {
                    aggAvgRetryRequestsPerTaskEl.textContent = '';
                }
            }
            if (aggAvgWallPerTaskEl) {
                const completedWall = data && data.avg_completed_wall_time_per_task;
                const allWall = data && data.avg_wall_time_per_task;
                const activeWall = data && data.active_wall_time_per_task;
                const v = completedWall || allWall || activeWall;
                const label = completedWall
                    ? 'Avg completed task wall time'
                    : 'Avg task wall time';
                aggAvgWallPerTaskEl.textContent = v ? `${label}: ${v}` : 'Avg task wall time: N/A';
            }

            if (aggEtaEl || aggRemainingTasksEl) {
                const remainingTasksLabel =
                    data && Object.prototype.hasOwnProperty.call(data, 'remaining_tasks_label') && data.remaining_tasks_label
                        ? data.remaining_tasks_label
                        : 'Number of remaining tasks';
                const showRemainingTasks =
                    typeof showRemainingTutorial !== 'undefined' && !!showRemainingTutorial;
                const activeEl = document.getElementById('active-tasks');
                const etaOptions = {
                    currentConfig,
                    activeTasksText: activeEl ? activeEl.textContent : '',
                };
                const renderEtaInfo = (tasksPayload) => {
                    try {
                        const etaInfo = computeEtaInfo(data, tasksPayload, etaOptions);
                        if (aggEtaEl) aggEtaEl.textContent = etaInfo.etaText;
                        if (aggRemainingTasksEl && showRemainingTasks) {
                            aggRemainingTasksEl.textContent =
                                `${remainingTasksLabel}: ${etaInfo.remainingTasks !== null ? etaInfo.remainingTasks : 'N/A'}`;
                        }
                    } catch (e) {
                        console.error('Error computing ETA:', e);
                        if (aggEtaEl) aggEtaEl.textContent = 'ETA remaining: N/A';
                        if (aggRemainingTasksEl && showRemainingTasks) aggRemainingTasksEl.textContent = `${remainingTasksLabel}: N/A`;
                    }
                };

                if (hasAggregateEtaTaskCounts(data)) {
                    renderEtaInfo(allTaskData);
                } else if (!allTaskData) {
                    fetch(buildAPIURL('/api/tasks/brief'))
                        .then(r => r.json())
                        .then(tasksPayload => renderEtaInfo(tasksPayload))
                        .catch(() => {
                            if (aggEtaEl) aggEtaEl.textContent = 'ETA remaining: N/A';
                            if (aggRemainingTasksEl && showRemainingTasks) aggRemainingTasksEl.textContent = `${remainingTasksLabel}: N/A`;
                        });
                } else {
                    renderEtaInfo(allTaskData);
                }
            }

            // Populate sidebar LLM inspect breakdown
            const sidebarInspect = document.getElementById('sidebar-llm-inspect');
            const sidebarHeader = document.getElementById('sidebar-llm-inspect-header');
            const sidebarLines = document.getElementById('sidebar-llm-inspect-lines');
            if (sidebarInspect && sidebarHeader && sidebarLines) {
                const inspected =
                    data && Object.prototype.hasOwnProperty.call(data, 'llm_inspected_tasks')
                        ? data.llm_inspected_tasks
                        : null;
                const total =
                    data && Object.prototype.hasOwnProperty.call(data, 'llm_inspected_total_tasks')
                        ? data.llm_inspected_total_tasks
                        : null;
                const counts = data && data.llm_error_category_counts ? data.llm_error_category_counts : null;
                if (typeof inspected === 'number' && typeof total === 'number') {
                    sidebarHeader.textContent = `LLM inspected: ${inspected} / ${total}`;
                    if (counts && typeof counts === 'object') {
                        const entries = Object.entries(counts)
                            .filter(([k, v]) => typeof v === 'number' && v > 0)
                            .sort((a, b) => b[1] - a[1]);
                        sidebarLines.innerHTML = entries
                            .map(([k, v]) => `<div>${k}: <strong>${v}</strong></div>`)
                            .join('');
                    } else {
                        sidebarLines.innerHTML = '';
                    }
                    sidebarInspect.style.display = '';
                } else {
                    sidebarInspect.style.display = 'none';
                }
            }
            // Current AWS instances line removed (agg-aws-container hidden in HTML)

            const args = (data.model_args && Object.keys(data.model_args).length)
                ? data.model_args
                : ((currentConfig && currentConfig.model_args) ? currentConfig.model_args : {});
            _renderAggregateConfigFlags(
                args,
                data,
                {
                    runIsActive: data.active_vm_count != null ? data.active_vm_count > 0 : !!(currentConfig && currentConfig.is_running),
                    fetchLiveStats: true,
                }
            );
            _initPromptLogLink();

            // "Since resume" toggle button
            const sessionEpoch = data && data.latest_session_start_epoch;
            if (sessionEpoch) window._aggSessionStartEpoch = sessionEpoch;
            const sinceBtn = document.getElementById('since-resume-toggle');
            const sinceLbl = document.getElementById('since-resume-label');
            if (sinceBtn && sessionEpoch) {
                sinceBtn.style.display = '';
                const isActive = !!window._aggSinceResumeActive;
                sinceBtn.style.background = isActive ? '#d4edda' : '#f5f5f5';
                sinceBtn.style.borderColor = isActive ? '#28a745' : '#aaa';
                sinceBtn.textContent = isActive ? 'Since resume ✓' : 'Since resume';
                sinceBtn.title = isActive
                    ? 'Showing stats for tasks completed after the latest session start; click to include all sessions'
                    : 'Click to filter stats to tasks completed after the latest session start';
                if (sinceLbl) {
                    if (isActive && data.since_ts) {
                        const dt = new Date(data.since_ts * 1000);
                        sinceLbl.textContent = `(tasks after ${dt.toLocaleTimeString()})`;
                        sinceLbl.style.display = '';
                    } else {
                        sinceLbl.style.display = 'none';
                    }
                }
                if (!sinceBtn._listenerAttached) {
                    sinceBtn.addEventListener('click', () => {
                        window._aggSinceResumeActive = !window._aggSinceResumeActive;
                        fetchRunningTime();
                    });
                    sinceBtn._listenerAttached = true;
                }
            }
        })
        .catch(error => console.error('Error fetching aggregate running time:', error));
}
