// ---------------------------------------------------------------------------
// vLLM engine stats (live throughput / queue from server log)
// ---------------------------------------------------------------------------
let _vllmFetchGeneration = 0; // incremented on run/config switch to discard stale responses
let _vllmSafetyTimeout = null; // safety-net setTimeout ID, cleared on switch

function _renderVllmStats(containerId, label, data) {
    const container = document.getElementById(containerId);
    if (!container) return;
    container.innerHTML = _formatVllmStatsHtml(label, data);
}

function _updateVllmSummary() {
    for (const [label, key] of [['policy', '_vllmLastPolicy'], ['grounding', '_vllmLastGrounding'], ['judge', '_vllmLastJudge']]) {
        const el = document.getElementById(`vllm-summary-${label}`);
        if (!el) continue;
        el.innerHTML = _formatVllmSummaryHtml(window[key]);
    }
}

function _fetchVllmEngineStats() {
    const gen = _vllmFetchGeneration;
    const policyPort = window._vllmPolicyPort || '8002';
    const groundingPort = window._vllmGroundingPort || '8001';
    const policyHost = window._vllmPolicyHost || window._vllmHost || '';
    const groundingHost = window._vllmGroundingHost || window._vllmHost || '';
    const policyHostParam = policyHost ? `&host=${encodeURIComponent(policyHost)}` : '';
    const groundingHostParam = groundingHost ? `&host=${encodeURIComponent(groundingHost)}` : '';
    const sinceParam = window._vllmSessionSince ? `&since=${window._vllmSessionSince}` : '';
    const serverParam = window._vllmServer ? `&server=${encodeURIComponent(window._vllmServer)}` : '';
    fetch(`/api/vllm-engine-stats?n=3&port=${policyPort}${policyHostParam}${sinceParam}${serverParam}&service=policy`)
        .then(r => r.json())
        .then(data => { if (gen !== _vllmFetchGeneration) return; window._vllmLastPolicy = data; _renderVllmStats('vllm-engine-stats-agg-policy', 'policy', data); _updateVllmSummary(); })
        .catch(() => { if (gen !== _vllmFetchGeneration) return; window._vllmLastPolicy = {lines:[]}; _renderVllmStats('vllm-engine-stats-agg-policy', 'policy', {lines: []}); _updateVllmSummary(); });
    fetch(`/api/vllm-engine-stats?n=3&port=${groundingPort}${groundingHostParam}${sinceParam}${serverParam}&service=grounding`)
        .then(r => r.json())
        .then(data => { if (gen !== _vllmFetchGeneration) return; window._vllmLastGrounding = data; _renderVllmStats('vllm-engine-stats-agg-grounding', 'grounding', data); _updateVllmSummary(); })
        .catch(() => { if (gen !== _vllmFetchGeneration) return; window._vllmLastGrounding = {lines:[]}; _renderVllmStats('vllm-engine-stats-agg-grounding', 'grounding', {lines: []}); _updateVllmSummary(); });
    const judgePort = window._vllmJudgePort;
    if (judgePort) {
        const judgeHost = window._vllmJudgeHost || window._vllmHost || '';
        const judgeHostParam = judgeHost ? `&host=${encodeURIComponent(judgeHost)}` : '';
        fetch(`/api/vllm-engine-stats?n=3&port=${judgePort}${judgeHostParam}${sinceParam}${serverParam}&service=judge`)
            .then(r => r.json())
            .then(data => { if (gen !== _vllmFetchGeneration) return; window._vllmLastJudge = data; _renderVllmStats('vllm-engine-stats-agg-judge', 'judge', data); _updateVllmSummary(); })
            .catch(() => { if (gen !== _vllmFetchGeneration) return; window._vllmLastJudge = {lines:[]}; _renderVllmStats('vllm-engine-stats-agg-judge', 'judge', {lines: []}); _updateVllmSummary(); });
    }
}

// Fetch saved vLLM stats snapshot for completed (inactive) runs
function _fetchSavedVllmStats() {
    const urlConfig = getConfigFromURL();
    if (!urlConfig.action_space || !urlConfig.observation_type || !urlConfig.model_name || !currentRunId) return;
    const params = new URLSearchParams({
        action_space: urlConfig.action_space,
        observation_type: urlConfig.observation_type,
        model_name: urlConfig.model_name,
        run_id: currentRunId,
    });
    fetch(`/api/vllm-saved-stats?${params}`)
        .then(r => r.json())
        .then(saved => {
            if (!saved || Object.keys(saved).length === 0) return;
            // Convert saved summary into the {lines: [...]} format used by _renderVllmStats
            for (const [service, key] of [['policy', '_vllmLastPolicy'], ['grounding', '_vllmLastGrounding'], ['judge', '_vllmLastJudge']]) {
                const svc = saved[service];
                if (svc && svc.lines) {
                    window[key] = {lines: svc.lines};
                    _renderVllmStats(`vllm-engine-stats-agg-${service}`, service, {lines: svc.lines});
                }
            }
            _updateVllmSummary();
        })
        .catch(() => {});
}

// Refresh vLLM engine stats periodically (every 30s), but only for active runs
setInterval(() => {
    if (window._vllmRunIsActive) _fetchVllmEngineStats();
}, 30000);
