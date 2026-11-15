(function (global) {
    const DONE_STATUSES = new Set(['Done', 'Done (Message Exit)', 'Done (Max Steps)', 'Done (Thought Exit)']);
    const ACTIVE_TASK_STATUSES = new Set(['Running', 'Preparing', 'Initializing', 'Evaluating']);

    function isConfigComplete(config) {
        return !!(config && config.action_space && config.observation_type && config.model_name);
    }

    function configsMatch(left, right) {
        return !!(
            left &&
            right &&
            (left.dataset || (typeof currentDataset === 'undefined' ? 'OSWorld' : currentDataset)) ===
                (right.dataset || (typeof currentDataset === 'undefined' ? 'OSWorld' : currentDataset)) &&
            left.action_space === right.action_space &&
            left.observation_type === right.observation_type &&
            left.model_name === right.model_name
        );
    }

    function formatConfigDisplayName(config) {
        return config.model_name;
    }

    function getConfigKey(config) {
        if (!isConfigComplete(config)) return null;
        return `${config.action_space}::${config.observation_type}::${config.model_name}`;
    }

    function appendAPIParam(url, key, value) {
        const separator = url.includes('?') ? '&' : '?';
        return `${url}${separator}${encodeURIComponent(key)}=${encodeURIComponent(value)}`;
    }

    function normalizeRunIdList(runIds, maxItems = Infinity) {
        if (!Array.isArray(runIds)) return [];
        const out = [];
        const seen = new Set();
        const limit = Number.isFinite(maxItems) ? Math.max(0, Math.floor(maxItems)) : Infinity;
        for (const runId of runIds) {
            if (typeof runId !== 'string') continue;
            const trimmed = runId.trim();
            if (!trimmed || seen.has(trimmed)) continue;
            seen.add(trimmed);
            out.push(trimmed);
            if (out.length >= limit) break;
        }
        return out;
    }

    function getActiveRunHost(run) {
        return typeof run?.active_host === 'string' ? run.active_host.trim() : '';
    }

    function getActiveRunKey(run) {
        const configKey = getConfigKey(run);
        if (!configKey || !run || !run.run_id) return null;
        const activeHost = getActiveRunHost(run);
        const dataset = run.dataset || (typeof currentDataset === 'undefined' ? 'OSWorld' : currentDataset);
        return `${dataset}::${configKey}::${run.run_id}${activeHost ? `::${activeHost}` : ''}`;
    }

    function shouldKeepExistingPartialRunCount(existingRun, incomingRun) {
        if (!existingRun || !incomingRun) return false;
        // Only suppress a "backwards" count for active runs, where a lower
        // incoming value is likely a transient/out-of-order poll.
        if (existingRun.is_running !== true || incomingRun.is_running !== true) return false;
        const existingCompleted = existingRun.completed_count;
        const incomingCompleted = incomingRun.completed_count;
        const existingTotal = existingRun.total_count;
        const incomingTotal = incomingRun.total_count;
        return (
            typeof existingCompleted === 'number' &&
            Number.isFinite(existingCompleted) &&
            typeof incomingCompleted === 'number' &&
            Number.isFinite(incomingCompleted) &&
            typeof existingTotal === 'number' &&
            Number.isFinite(existingTotal) &&
            typeof incomingTotal === 'number' &&
            Number.isFinite(incomingTotal) &&
            existingTotal === incomingTotal &&
            incomingCompleted < existingCompleted &&
            incomingCompleted < incomingTotal
        );
    }

    function mergeRunCountFields(nextRun, existingRun) {
        if (!nextRun || !existingRun) return false;
        if (nextRun.completion_summary_stale === true) {
            const hadCompleted = typeof nextRun.completed_count === 'number';
            const hadTotal = typeof nextRun.total_count === 'number';
            delete nextRun.completed_count;
            delete nextRun.total_count;
            return hadCompleted || hadTotal;
        }
        if (shouldKeepExistingPartialRunCount(existingRun, nextRun)) {
            nextRun.completed_count = existingRun.completed_count;
            nextRun.total_count = existingRun.total_count;
            return true;
        }
        let changed = false;
        if (
            typeof nextRun.completed_count !== 'number' &&
            typeof existingRun.completed_count === 'number'
        ) {
            nextRun.completed_count = existingRun.completed_count;
            changed = true;
        }
        if (
            typeof nextRun.total_count !== 'number' &&
            typeof existingRun.total_count === 'number'
        ) {
            nextRun.total_count = existingRun.total_count;
            changed = true;
        }
        return changed;
    }

    function getRunSortValue(run) {
        if (typeof run?.latest_update === 'number' && Number.isFinite(run.latest_update)) {
            return run.latest_update;
        }
        if (typeof run?.mtime === 'number' && Number.isFinite(run.mtime)) {
            return run.mtime;
        }

        const rawTimestamp = typeof run?.timestamp === 'string'
            ? run.timestamp
            : (typeof run?.run_id === 'string' ? run.run_id.replace(/^run_/, '') : '');
        const digitsOnly = rawTimestamp.replace(/\D/g, '').slice(0, 14);
        return digitsOnly ? Number.parseInt(digitsOnly, 10) : 0;
    }

    function sortRunsNewestFirst(runs) {
        return [...runs].sort((left, right) => {
            const sortDiff = getRunSortValue(right) - getRunSortValue(left);
            if (sortDiff !== 0) return sortDiff;
            return String(right?.run_id || '').localeCompare(String(left?.run_id || ''));
        });
    }

    function buildFallbackRunFromSummary(summaryRun, existingRun = null) {
        const run = existingRun
            ? { ...existingRun }
            : {
                run_id: summaryRun.run_id,
                timestamp: summaryRun.run_id.replace(/^run_/, ''),
                is_running: false,
            };
        const completedCount = typeof summaryRun.completed_count === 'number'
            ? summaryRun.completed_count
            : (typeof summaryRun.total === 'number' ? summaryRun.total : undefined);
        const totalCount = typeof summaryRun.total_count === 'number'
            ? summaryRun.total_count
            : undefined;
        // available-runs is the authoritative source for counts. Flag
        // summary data may be cached longer and can lag after a result is
        // rewritten (for example, when a completed task is marked ERROR).
        // Use it only to fill fields the available-run entry does not have.
        if (
            typeof run.completed_count !== 'number' &&
            typeof completedCount === 'number'
        ) {
            run.completed_count = completedCount;
        }
        if (
            typeof run.total_count !== 'number' &&
            typeof totalCount === 'number'
        ) {
            run.total_count = totalCount;
        }
        return run;
    }

    function formatActiveRunTitle(run) {
        const runId = run?.run_id || '(unknown run)';
        const activeHost = getActiveRunHost(run);
        return activeHost ? `${activeHost} · ${runId}` : runId;
    }

    function formatActiveRunHostSummary(run) {
        const activeHost = getActiveRunHost(run);
        if (activeHost) {
            const activeCount = Number(run.active_task_count);
            return Number.isFinite(activeCount) && activeCount > 0
                ? `${activeCount} active`
                : '';
        }

        const activeHosts = run && run.active_hosts;
        if (activeHosts && typeof activeHosts === 'object' && !Array.isArray(activeHosts)) {
            const parts = Object.entries(activeHosts)
                .filter(([host, count]) => host && Number(count) > 0)
                .sort((left, right) => {
                    const countDelta = Number(right[1]) - Number(left[1]);
                    if (countDelta !== 0) return countDelta;
                    return String(left[0]).localeCompare(String(right[0]));
                })
                .map(([host, count]) => `${host}:${Number(count)}`);
            if (parts.length > 0) return parts.join(', ');
        }

        const batchCommandKey = typeof run.batch_command_key === 'string'
            ? run.batch_command_key.trim()
            : '';
        const serverKey = typeof run.server === 'string' ? run.server.trim() : '';
        return batchCommandKey || serverKey;
    }

    function _formatDurationHM(seconds) {
        if (!seconds || seconds <= 0) return '0m';
        const h = Math.floor(seconds / 3600);
        const m = Math.floor((seconds % 3600) / 60);
        if (h > 0) return `${h}h ${m}m`;
        return `${m}m`;
    }

    function _computeGroupStats(label, runs, options = {}) {
        const completedLabel = options.completedLabel || label;
        const completedRuns = runs.filter(r => r && r.is_complete);
        const n = completedRuns.length;
        let html = '';
        if (n > 0) {
            const pcts = completedRuns.map(r => r.pct);
            const mean = pcts.reduce((s, p) => s + p, 0) / n;
            let std = 0;
            if (n > 1) {
                const variance = pcts.reduce((s, p) => s + (p - mean) ** 2, 0) / (n - 1);
                std = Math.sqrt(variance);
            }
            const totalSec = completedRuns.reduce((s, r) => s + (r.running_seconds || 0), 0);
            const avgSec = Math.floor(totalSec / n);
            const stdPart = n > 1 ? ` &plusmn; ${std.toFixed(1)}%` : '';
            html = `<strong>${completedLabel}</strong>: ${mean.toFixed(1)}%${stdPart} (n=${n})`;
            if (totalSec > 0) {
                html += `<br>Total time: ${_formatDurationHM(totalSec)} &middot; Avg: ${_formatDurationHM(avgSec)}`;
            }
        } else {
            html = `<strong>${completedLabel}</strong>: No completed runs`;
        }
        const allPcts = runs.filter(r => r && r.pct != null).map(r => r.pct);
        const nAll = allPcts.length;
        if (nAll > 0 && nAll > n) {
            const meanAll = allPcts.reduce((s, p) => s + p, 0) / nAll;
            let stdAll = 0;
            if (nAll > 1) {
                const varAll = allPcts.reduce((s, p) => s + (p - meanAll) ** 2, 0) / (nAll - 1);
                stdAll = Math.sqrt(varAll);
            }
            const stdPartAll = nAll > 1 ? ` &plusmn; ${stdAll.toFixed(1)}%` : '';
            html += `<br><strong>${label}</strong> (all runs): ${meanAll.toFixed(1)}%${stdPartAll} (n=${nAll})`;
        }
        return html;
    }

    function _normalizeArgFilterValue(value) {
        if (value === undefined || value === null) return '(not set)';
        return typeof value === 'object' ? JSON.stringify(value) : String(value);
    }

    function normalizeArgFilterMap(filters) {
        if (!filters || typeof filters !== 'object' || Array.isArray(filters)) {
            return null;
        }
        const normalized = {};
        Object.entries(filters).forEach(([key, value]) => {
            if (!key) return;
            normalized[key] = _normalizeArgFilterValue(value);
        });
        return Object.keys(normalized).length > 0 ? normalized : null;
    }

    function parseTaskScore(task) {
        const directScore = task?.status?.result_score;
        if (typeof directScore === 'number' && !Number.isNaN(directScore)) {
            return directScore;
        }

        const raw = task?.status?.result;
        if (raw === null || raw === undefined) return NaN;
        const text = String(raw).trim();
        if (!text) return NaN;

        let firstLine = text.split('\n')[0].trim();
        if (firstLine.toLowerCase().startsWith('score:')) {
            firstLine = firstLine.slice(6).trim();
        }
        const token = firstLine.split(/\s+/)[0]?.replace(',', '.');
        const parsed = Number.parseFloat(token);
        if (!Number.isNaN(parsed)) return parsed;

        const m = text.match(/-?\d+(?:\.\d+)?/);
        return m ? Number.parseFloat(m[0]) : NaN;
    }

    function isDoneTaskStatus(status) {
        return DONE_STATUSES.has(status);
    }

    function isActiveTask(task) {
        const status = task?.status || {};
        return status.currently_running === true ||
            (status.currently_running === undefined && ACTIVE_TASK_STATUSES.has(status.status));
    }

    function isCompletedTask(task) {
        return isDoneTaskStatus(task?.status?.status);
    }

    function isErrorTask(task) {
        const status = task?.status?.status;
        return status === 'Error' || (typeof status === 'string' && status.startsWith('Error'));
    }

    function getTaskStatusPresentation(status) {
        switch (status) {
            case 'Not Started':
                return { statusClass: 'status-not-started', statusIcon: 'fa-hourglass-start' };
            case 'Preparing':
            case 'Initializing':
            case 'Evaluating':
                return { statusClass: 'status-preparing', statusIcon: 'fa-spinner fa-pulse' };
            case 'Running':
                return { statusClass: 'status-running', statusIcon: 'fa-running' };
            case 'Done':
            case 'Done (Message Exit)':
            case 'Done (Max Steps)':
            case 'Done (Thought Exit)':
                return { statusClass: 'status-completed', statusIcon: 'fa-check-circle' };
            case 'Error':
                return { statusClass: 'status-error', statusIcon: 'fa-exclamation-circle' };
            default:
                return { statusClass: 'status-unknown', statusIcon: 'fa-question-circle' };
        }
    }

    function isZeroScore(score) {
        return typeof score === 'number' && !Number.isNaN(score) && Math.abs(score) < 1e-12;
    }

    function isCompletedSuccessTask(task) {
        if (!isDoneTaskStatus(task?.status?.status)) return false;
        const score = parseTaskScore(task);
        return !Number.isNaN(score) && score > 0.9;
    }

    function isCompletedFailTask(task) {
        if (!isDoneTaskStatus(task?.status?.status)) return false;
        return isZeroScore(parseTaskScore(task));
    }

    function _positiveEtaNumber(value) {
        const parsed = typeof value === 'number' ? value : Number.parseFloat(value);
        return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
    }

    function _nonNegativeEtaNumber(value) {
        const parsed = typeof value === 'number' ? value : Number.parseFloat(value);
        return Number.isFinite(parsed) && parsed >= 0 ? parsed : null;
    }

    function _formatEtaSeconds(seconds) {
        const safeSeconds = Math.max(0, Number.isFinite(seconds) ? seconds : 0);
        const h = Math.floor(safeSeconds / 3600);
        const m = Math.floor((safeSeconds % 3600) / 60);
        const sec = Math.floor(safeSeconds % 60);
        if (h > 0) return `${h}h ${m}m ${sec}s`;
        if (m > 0) return `${m}m ${sec}s`;
        return `${sec}s`;
    }

    function _formatEtaSecondsRange(lowSeconds, highSeconds) {
        const lowText = _formatEtaSeconds(lowSeconds);
        const highText = _formatEtaSeconds(highSeconds);
        return lowText === highText ? lowText : `${lowText} - ${highText}`;
    }

    function _formatEtaNumber(value) {
        if (!Number.isFinite(value)) return 'N/A';
        const rounded = Math.round(value);
        if (Math.abs(value - rounded) < 0.05) return `${rounded}`;
        return value.toFixed(1);
    }

    function _taskCountsFromPayload(tasksPayload) {
        if (!tasksPayload || typeof tasksPayload !== 'object') return null;

        let totalTasks = 0;
        let completedTasks = 0;
        Object.values(tasksPayload).forEach(tasks => {
            if (!Array.isArray(tasks)) return;
            totalTasks += tasks.length;
            tasks.forEach(task => {
                const status = task && task.status && task.status.status;
                if (isDoneTaskStatus(status)) completedTasks += 1;
            });
        });

        return { totalTasks, completedTasks };
    }

    function _etaTaskCountsFromAggregate(data) {
        if (!data || typeof data !== 'object') return null;

        const remainingTasks = _nonNegativeEtaNumber(data.remaining_tasks);
        if (remainingTasks !== null) {
            return {
                totalTasks: null,
                completedTasks: null,
                remainingTasks,
            };
        }

        const totalTasks = _nonNegativeEtaNumber(data.total_tasks);
        const completedTasks = _nonNegativeEtaNumber(data.completed_tasks);
        if (totalTasks === null || completedTasks === null) return null;

        return {
            totalTasks,
            completedTasks,
            remainingTasks: Math.max(0, totalTasks - completedTasks),
        };
    }

    function _etaNumEnvs(data, options = {}) {
        const aggregateNumEnvs = _positiveEtaNumber(data && data.num_envs);
        if (aggregateNumEnvs !== null) return aggregateNumEnvs;

        const rawConfigNumEnvs = options.currentConfig?.model_args?.num_envs;
        const configNumEnvs = _positiveEtaNumber(rawConfigNumEnvs);
        if (configNumEnvs !== null) return configNumEnvs;

        return _positiveEtaNumber(options.activeTasksText);
    }

    function _sumPositiveEtaNumbers(values) {
        let total = 0;
        let seen = false;
        values.forEach(value => {
            const parsed = _positiveEtaNumber(value);
            if (parsed === null) return;
            total += parsed;
            seen = true;
        });
        return seen ? total : null;
    }

    function _etaCompletedStepsPerTask(data) {
        const completedSteps = _positiveEtaNumber(
            data && data.avg_completed_steps_per_task
        );
        if (completedSteps !== null) return completedSteps;

        return _positiveEtaNumber(data && data.avg_steps_per_task);
    }

    function _etaCurrentStepSeconds(data) {
        const currentStepSeconds = _positiveEtaNumber(
            data && data.current_step_time_seconds
        );
        if (currentStepSeconds !== null) return currentStepSeconds;

        const activeLlm = _positiveEtaNumber(
            data && data.active_avg_llm_time_per_step_seconds
        );
        if (activeLlm !== null) return activeLlm;

        const activePhaseSeconds = _sumPositiveEtaNumbers([
            data && data.active_avg_policy_time_per_step_seconds,
            data && data.active_avg_grounding_time_per_step_seconds,
            data && data.active_avg_judge_time_per_step_seconds,
        ]);
        if (activePhaseSeconds !== null) return activePhaseSeconds;

        const avgLlm = _positiveEtaNumber(data && data.avg_llm_time_per_step_seconds);
        if (avgLlm !== null) return avgLlm;

        return _sumPositiveEtaNumbers([
            data && data.avg_policy_time_per_step_seconds,
            data && data.avg_grounding_time_per_step_seconds,
            data && data.avg_judge_time_per_step_seconds,
        ]);
    }

    function _etaWallSeconds(data) {
        const avgCompletedWall = _positiveEtaNumber(
            data && data.avg_completed_wall_time_per_task_seconds
        );
        if (avgCompletedWall !== null) return avgCompletedWall;

        const avgWall = _positiveEtaNumber(data && data.avg_wall_time_per_task_seconds);
        if (avgWall !== null) return avgWall;

        const wallSeconds = _positiveEtaNumber(data && data.wall_seconds);
        const wallCount = _positiveEtaNumber(data && data.tasks_with_wall_count);
        if (wallSeconds !== null && wallCount !== null) return wallSeconds / wallCount;

        return null;
    }

    function _etaWallPercentileRange(data) {
        const completedP50 = _positiveEtaNumber(
            data && data.completed_wall_p50_seconds
        );
        const completedP90 = _positiveEtaNumber(
            data && data.completed_wall_p90_seconds
        );
        if (completedP50 !== null && completedP90 !== null) {
            return {
                p50: completedP50,
                p90: completedP90,
                source: 'completed task wall p50/p90',
            };
        }

        const p50 = _positiveEtaNumber(data && data.wall_p50_seconds);
        const p90 = _positiveEtaNumber(data && data.wall_p90_seconds);
        if (p50 !== null && p90 !== null) {
            return { p50, p90, source: 'task wall p50/p90' };
        }

        return null;
    }

    function _etaTaskOverheadSeconds(data) {
        const overhead = _sumPositiveEtaNumbers([
            data && data.avg_setup_time_seconds,
            data && data.avg_post_task_time_seconds,
        ]);
        return overhead !== null ? overhead : 0;
    }

    // Finish time of `queued` equal-length tasks handed to the earliest-free of
    // `numSlots` workers, whose current free times are `slotSeeds`.
    function _etaSlotMakespan(slotSeeds, numSlots, queued, taskSeconds) {
        const slots = slotSeeds.slice();
        while (slots.length < numSlots) slots.push(0);
        for (let i = 0; i < queued; i++) {
            let minIdx = 0;
            for (let j = 1; j < slots.length; j++) {
                if (slots[j] < slots[minIdx]) minIdx = j;
            }
            slots[minIdx] += taskSeconds;
        }
        return slots.length ? Math.max(...slots) : 0;
    }

    function hasAggregateEtaTaskCounts(data) {
        return _etaTaskCountsFromAggregate(data) !== null;
    }

    function computeEtaInfo(data, tasksPayload = null, options = {}) {
        let etaText = 'ETA remaining: N/A';
        let remainingTasks = null;

        const aggregateCounts = _etaTaskCountsFromAggregate(data);
        if (aggregateCounts) {
            remainingTasks = aggregateCounts.remainingTasks;
        } else {
            const taskCounts = _taskCountsFromPayload(tasksPayload);
            if (taskCounts) {
                remainingTasks = Math.max(
                    0,
                    taskCounts.totalTasks - taskCounts.completedTasks
                );
            }
        }

        if (remainingTasks === null) {
            return { etaText, remainingTasks };
        }
        if (remainingTasks <= 0) {
            return { etaText: 'ETA remaining: 0s', remainingTasks };
        }

        const numEnvs = _etaNumEnvs(data, options);
        if (!numEnvs || numEnvs <= 0) {
            return { etaText, remainingTasks };
        }

        const batches = Math.ceil(remainingTasks / numEnvs);
        const taskOverheadSeconds = _etaTaskOverheadSeconds(data);

        // Preferred: simulate the worker queue. In-flight tasks occupy their
        // slot for their expected remaining wall (+ post-task); queued tasks
        // take mean wall + setup/post each on the earliest-free slot.
        const meanWall = _positiveEtaNumber(data && data.eta_task_wall_seconds)
            ?? _positiveEtaNumber(data && data.avg_completed_wall_time_per_task_seconds);
        const activeRemaining = data && data.active_remaining_wall_seconds;
        if (meanWall !== null && Array.isArray(activeRemaining)) {
            // Workers actually running (host VM caps can hold this below num_envs).
            const activeWorkers = _positiveEtaNumber(data.active_worker_vm_count);
            const slotCount = activeWorkers !== null
                ? Math.min(numEnvs, activeWorkers)
                : numEnvs;
            // Steps run slower/faster now than the history the walls came from
            // (e.g. another run sharing vLLM): scale walls by current/avg LLM step.
            const activeLlm = _positiveEtaNumber(data.active_avg_llm_time_per_step_seconds);
            const avgLlm = _positiveEtaNumber(data.avg_llm_time_per_step_seconds);
            const loadFactor = activeLlm !== null && avgLlm !== null
                ? Math.min(2, Math.max(0.5, activeLlm / avgLlm))
                : 1;
            const postSeconds = _positiveEtaNumber(data.avg_post_task_time_seconds) || 0;
            const running = activeRemaining
                .map(v => Math.max(0, Number(v) || 0) * loadFactor + postSeconds)
                .sort((a, b) => b - a)
                .slice(0, remainingTasks);
            // Deferred post-task VMs are not workers; they only owe post-task.
            const deferred = Math.min(
                remainingTasks - running.length,
                _positiveEtaNumber(data.deferred_pending_task_count) || 0
            );
            const queued = remainingTasks - running.length - deferred;
            const lowEstimate = Math.max(
                deferred > 0 ? postSeconds : 0,
                _etaSlotMakespan(
                    running, slotCount, queued, meanWall * loadFactor + taskOverheadSeconds
                )
            );
            // Tail from one population: completed p90 minus completed mean.
            const p90 = _positiveEtaNumber(data.completed_wall_p90_seconds);
            const completedMean = _positiveEtaNumber(
                data.avg_completed_wall_time_per_task_seconds
            );
            const tailSeconds = p90 !== null && completedMean !== null
                ? Math.max(0, p90 - completedMean) * loadFactor
                : 0;
            const loadLabel = Math.abs(loadFactor - 1) >= 0.05
                ? ` x${loadFactor.toFixed(2)} step load`
                : '';
            const overheadLabel = taskOverheadSeconds > 0 ? ' + setup/post' : '';
            etaText =
                `ETA remaining: ${_formatEtaSecondsRange(lowEstimate, lowEstimate + tailSeconds)} ` +
                `(${_formatEtaNumber(running.length)} running + ` +
                `${_formatEtaNumber(queued)} queued on ${_formatEtaNumber(slotCount)} workers; ` +
                `mean task wall${loadLabel}${overheadLabel}` +
                `${tailSeconds > 0 ? '; high adds p90 tail' : ''})`;
            return { etaText, remainingTasks };
        }

        const wallRange = _etaWallPercentileRange(data);
        if (wallRange !== null) {
            const source = taskOverheadSeconds > 0
                ? `${wallRange.source} + avg setup/post`
                : wallRange.source;
            const lowEstimate = batches * (wallRange.p50 + taskOverheadSeconds);
            const highEstimate = batches * (wallRange.p90 + taskOverheadSeconds);
            etaText =
                `ETA remaining: ${_formatEtaSecondsRange(lowEstimate, highEstimate)} ` +
                `(${_formatEtaNumber(remainingTasks)} tasks / ` +
                `${_formatEtaNumber(numEnvs)} envs = ${batches} batches x ` +
                `${source})`;
            return { etaText, remainingTasks };
        }

        const avgWallPerTaskSec = _etaWallSeconds(data);
        if (avgWallPerTaskSec !== null) {
            const avgTaskSeconds = avgWallPerTaskSec + taskOverheadSeconds;
            const source = taskOverheadSeconds > 0
                ? 'avg task wall + avg setup/post'
                : 'avg task wall';
            etaText =
                `ETA remaining (approx): ${_formatEtaSeconds(batches * avgTaskSeconds)} ` +
                `(${batches} batches x ${source})`;
            return { etaText, remainingTasks };
        }

        const avgCompletedSteps = _etaCompletedStepsPerTask(data);
        const currentStepSeconds = _etaCurrentStepSeconds(data);
        if (avgCompletedSteps !== null && currentStepSeconds !== null) {
            const estimatedSeconds =
                (remainingTasks * avgCompletedSteps * currentStepSeconds) / numEnvs;
            etaText =
                `ETA remaining: ${_formatEtaSeconds(estimatedSeconds)} ` +
                `(${_formatEtaNumber(remainingTasks)} tasks x ` +
                `${_formatEtaNumber(avgCompletedSteps)} avg completed steps x ` +
                `${_formatEtaSeconds(currentStepSeconds)}/step / ` +
                `${_formatEtaNumber(numEnvs)} envs)`;
            return { etaText, remainingTasks };
        }

        return { etaText, remainingTasks };
    }

    function isWrongDataTask(task) {
        return task?.status?.llm_wrong_data === true;
    }

    function isWrongDataTutorialTask(task) {
        return task?.status?.llm_wrong_data_tutorial === true;
    }

    function isWrongDataEvaluationTask(task) {
        return task?.status?.llm_wrong_data_evaluation === true;
    }

    function isState1MismatchTask(task) {
        return task?.status?.state1_mismatch === true;
    }

    function summarizeTaskList(tasks, options = {}) {
        let totalTasks = Array.isArray(tasks) ? tasks.length : 0;
        let activeTasks = 0;
        let completedTasks = 0;
        let errorTasks = 0;
        let wrongDataTasks = 0;
        let totalScore = 0;

        (tasks || []).forEach(task => {
            if (isActiveTask(task)) {
                activeTasks++;
            } else if (isCompletedTask(task)) {
                completedTasks++;
                const score = parseTaskScore(task);
                if (!Number.isNaN(score) && score >= 0 && score <= 1) {
                    totalScore += score;
                }
            } else if (isErrorTask(task)) {
                errorTasks++;
            }

            if (options.mismatchMode) {
                if (isState1MismatchTask(task)) wrongDataTasks++;
            } else if (isWrongDataTask(task)) {
                wrongDataTasks++;
            }
        });

        return {
            totalTasks,
            activeTasks,
            completedTasks,
            errorTasks,
            wrongDataTasks,
            totalScore,
        };
    }

    function summarizeTaskData(data, options = {}) {
        const summary = {
            totalTasks: 0,
            activeTasks: 0,
            completedTasks: 0,
            errorTasks: 0,
            wrongDataTasks: 0,
            totalScore: 0,
        };

        Object.values(data || {}).forEach(tasks => {
            const taskSummary = summarizeTaskList(tasks, options);
            summary.totalTasks += taskSummary.totalTasks;
            summary.activeTasks += taskSummary.activeTasks;
            summary.completedTasks += taskSummary.completedTasks;
            summary.errorTasks += taskSummary.errorTasks;
            summary.wrongDataTasks += taskSummary.wrongDataTasks;
            summary.totalScore += taskSummary.totalScore;
        });

        return summary;
    }

    function filterTaskDataByFilter(data, filter) {
        if (filter === 'all') return data;

        const filteredData = {};
        Object.entries(data || {}).forEach(([taskType, tasks]) => {
            let filteredTasks = [];
            if (filter === 'active') {
                filteredTasks = tasks.filter(task => isActiveTask(task));
            } else if (filter === 'completed') {
                filteredTasks = tasks.filter(task => isCompletedTask(task));
            } else if (filter === 'completed_success') {
                filteredTasks = tasks.filter(task => isCompletedSuccessTask(task));
            } else if (filter === 'completed_fail') {
                filteredTasks = tasks.filter(task => isCompletedFailTask(task));
            } else if (filter === 'error') {
                filteredTasks = tasks.filter(task => isErrorTask(task));
            } else if (filter === 'wrong_data') {
                filteredTasks = tasks.filter(task => isWrongDataTask(task));
            } else if (filter === 'wrong_data_tutorial') {
                filteredTasks = tasks.filter(task => isWrongDataTutorialTask(task));
            } else if (filter === 'wrong_data_evaluation') {
                filteredTasks = tasks.filter(task => isWrongDataEvaluationTask(task));
            } else if (filter === 'state1_mismatch') {
                filteredTasks = tasks.filter(task => isState1MismatchTask(task));
            }
            if (filteredTasks.length > 0) {
                filteredData[taskType] = filteredTasks;
            }
        });
        return filteredData;
    }

    function calculateCategoryStats(data) {
        const stats = {};

        Object.entries(data).forEach(([taskType, tasks]) => {
            let totalTasks = tasks.length;
            let completedTasks = 0;
            let runningTasks = 0;
            let errorTasks = 0;
            let totalScore = 0;
            let totalSteps = 0;
            let completedWithSteps = 0;

            tasks.forEach(task => {
                const status = task.status.status;

                if (['Done', 'Done (Message Exit)', 'Done (Max Steps)', 'Done (Thought Exit)'].includes(status)) {
                    completedTasks++;

                    const score = parseTaskScore(task);
                    if (!Number.isNaN(score) && score >= 0 && score <= 1) {
                        totalScore += score;
                    }

                    if (task.status.progress && task.status.progress > 0) {
                        totalSteps += task.status.progress;
                        completedWithSteps++;
                    }

                } else if (task.status.currently_running === true ||
                    (task.status.currently_running === undefined && ['Running', 'Preparing', 'Initializing', 'Evaluating'].includes(status))) {
                    runningTasks++;

                } else if (status === 'Error' || status.startsWith('Error')) {
                    errorTasks++;
                }
            });

            const avgScore = completedTasks > 0 ? totalScore / completedTasks : 0;
            const avgSteps = completedWithSteps > 0 ? totalSteps / completedWithSteps : 0;
            const completionRate = totalTasks > 0 ? (completedTasks / totalTasks * 100) : 0;

            stats[taskType] = {
                total_tasks: totalTasks,
                completed_tasks: completedTasks,
                running_tasks: runningTasks,
                error_tasks: errorTasks,
                total_score: Math.round(totalScore * 100) / 100,
                avg_score: Math.round(avgScore * 10000) / 10000,
                avg_steps: Math.round(avgSteps * 10) / 10,
                completion_rate: Math.round(completionRate * 10) / 10
            };
        });

        return stats;
    }

    function _formatVllmStatsHtml(label, data) {
        if (!data.lines || data.lines.length === 0) {
            return `<div style="font-size: 10px; color: #555; margin-top: 2px;">vLLM ${label} engine stats: <span style="color:#666;">None</span></div>`;
        }
        const formatted = data.lines.map(line => {
            const m = line.match(/Engine \d+:\s*(.*)/);
            const content = m ? m[1] : line;
            return content
                .replace(/(Running:\s*\d+ reqs)/g, '<span style="color:#f0ad4e;">$1</span>')
                .replace(/(Waiting:\s*\d+ reqs)/g, '<span style="color:#d9534f;">$1</span>')
                .replace(/(GPU KV cache usage:\s*[\d.]+%)/g, '<span style="color:#5bc0de;">$1</span>');
        });
        const timestamps = data.lines.map(line => {
            const tm = line.match(/INFO\s+([\d-]+\s+[\d:]+)/);
            return tm ? tm[1] : '';
        });
        let html = `<div style="font-size: 10px; color: #777; margin-top: 2px;">vLLM ${label} engine stats (recent):</div>`;
        formatted.forEach((f, i) => {
            const ts = timestamps[i] ? `<span style="color:#555;">[${timestamps[i]}]</span> ` : '';
            html += `<div style="font-size: 10.5px; color: #aaa; font-family: monospace; line-height: 1.4; margin-left: 8px;">${ts}${f}</div>`;
        });
        return html;
    }

    function _formatVllmSummaryHtml(data) {
        if (!data || !data.lines || data.lines.length === 0) return '';

        let sumR = 0, sumW = 0, sumKVUsage = 0, sumKVHit = 0, sumMM = 0, cntKVUsage = 0, cntKVHit = 0, cntMM = 0;
        for (const line of data.lines) {
            const rm = line.match(/Running:\s*(\d+)/);
            const wm = line.match(/Waiting:\s*(\d+)/);
            const ku = line.match(/GPU KV cache usage:\s*([\d.]+)%/);
            const kh = line.match(/Prefix cache hit rate:\s*([\d.]+)%/);
            const mm2 = line.match(/MM cache hit rate:\s*([\d.]+)%/);
            if (rm) sumR += parseInt(rm[1]);
            if (wm) sumW += parseInt(wm[1]);
            if (ku) { sumKVUsage += parseFloat(ku[1]); cntKVUsage++; }
            if (kh) { sumKVHit += parseFloat(kh[1]); cntKVHit++; }
            if (mm2) { sumMM += parseFloat(mm2[1]); cntMM++; }
        }
        const n = data.lines.length;
        const r = Math.round(sumR / n); const w = Math.round(sumW / n);
        const wColor = w > 0 ? '#d9534f' : '#5cb85c';
        let html = `| <span style="color:#f0ad4e;">${r} run</span>, <span style="color:${wColor};">${w} wait</span>`;
        if (cntKVUsage) html += `, <span style="color:#5bc0de;">${(sumKVUsage / cntKVUsage).toFixed(1)}% KV</span>`;
        if (cntKVHit) html += `, <span style="color:#4dd0e1;">${(sumKVHit / cntKVHit).toFixed(1)}% prefix</span>`;
        if (cntMM) html += `, <span style="color:#a78bfa;">${(sumMM / cntMM).toFixed(1)}% MM</span>`;
        return html;
    }

    const helpers = {
        DONE_STATUSES,
        ACTIVE_TASK_STATUSES,
        isConfigComplete,
        configsMatch,
        formatConfigDisplayName,
        getConfigKey,
        appendAPIParam,
        normalizeRunIdList,
        getActiveRunHost,
        getActiveRunKey,
        shouldKeepExistingPartialRunCount,
        mergeRunCountFields,
        getRunSortValue,
        sortRunsNewestFirst,
        buildFallbackRunFromSummary,
        formatActiveRunTitle,
        formatActiveRunHostSummary,
        _formatDurationHM,
        _computeGroupStats,
        _normalizeArgFilterValue,
        normalizeArgFilterMap,
        parseTaskScore,
        isDoneTaskStatus,
        isActiveTask,
        isCompletedTask,
        isErrorTask,
        getTaskStatusPresentation,
        isZeroScore,
        isCompletedSuccessTask,
        isCompletedFailTask,
        _positiveEtaNumber,
        _nonNegativeEtaNumber,
        _formatEtaSeconds,
        _formatEtaSecondsRange,
        _formatEtaNumber,
        _taskCountsFromPayload,
        _etaTaskCountsFromAggregate,
        _etaNumEnvs,
        _sumPositiveEtaNumbers,
        _etaCompletedStepsPerTask,
        _etaCurrentStepSeconds,
        _etaWallSeconds,
        _etaWallPercentileRange,
        _etaTaskOverheadSeconds,
        hasAggregateEtaTaskCounts,
        computeEtaInfo,
        isWrongDataTask,
        isWrongDataTutorialTask,
        isWrongDataEvaluationTask,
        isState1MismatchTask,
        summarizeTaskList,
        summarizeTaskData,
        filterTaskDataByFilter,
        calculateCategoryStats,
        _formatVllmStatsHtml,
        _formatVllmSummaryHtml,
    };

    global.OSWorldMonitorHelpers = helpers;
    Object.assign(global, helpers);
    if (typeof window !== 'undefined' && window !== global) {
        window.OSWorldMonitorHelpers = helpers;
        Object.assign(window, helpers);
    }
})(typeof globalThis !== 'undefined' ? globalThis : window);
