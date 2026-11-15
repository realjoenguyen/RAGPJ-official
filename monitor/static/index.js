const RUN_LIST_STATUS_REFRESH_MS = 60000;
const ACTIVE_RUNS_REFRESH_MS = 15000;
const LAST_CONFIG_STORAGE_KEY = 'osworld_monitor_last_config';

function getLastConfigStorageKey(dataset = currentDataset) {
    return `${LAST_CONFIG_STORAGE_KEY}::${dataset || 'OSWorld'}`;
}

document.addEventListener('DOMContentLoaded', () => {
    initDatasetSelector();
    const initialUrlConfig = getConfigFromURL();
    const initialPersistedConfig = isConfigComplete(initialUrlConfig)
        ? null
        : getPersistedLastConfig();
    const initialConfig = isConfigComplete(initialUrlConfig)
        ? initialUrlConfig
        : (initialPersistedConfig || initialUrlConfig);
    let initialSidebarDataPromise = Promise.resolve();
    if (!isConfigComplete(initialUrlConfig) && isConfigComplete(initialConfig)) {
        updateURLWithConfig(initialConfig);
    }
    fetchActiveRuns({ forceRefresh: false });
    if (isConfigComplete(initialConfig)) {
        showCurrentConfigInConfigList(initialConfig);
        initialSidebarDataPromise = fetchFastSidebarData({
            config: initialConfig,
            forceRefresh: true,
        });
    }

    // Resolve the active config first, then load runs and data for that config.
    // The full config list can scan a large results tree, so load it as
    // sidebar background data instead of blocking the first run render.
    fetchConfig().then(() => {
        const activeConfig = isConfigComplete(currentConfig)
            ? currentConfig
            : getActiveConfigurationSelection();
        const activeConfigKey = getConfigKey(activeConfig);
        const initialConfigKey = getConfigKey(initialConfig);
        const fastSidebarDataPromise = (
            activeConfigKey &&
            activeConfigKey === initialConfigKey
        )
            ? initialSidebarDataPromise
            : fetchFastSidebarData({ config: activeConfig, forceRefresh: true });

        waitForFastSidebarBeforeHeavy(fastSidebarDataPromise).finally(() => {
            // fetchConfig must complete first so currentConfig is populated
            // before fetchRunningTime reads currentConfig.model_args for flags.
            fetchRunningTime();
            fetchTasks({ forceRefresh: currentConfig && currentConfig.is_running === true });
            fetchFlagSummary().then(() => _updateFlagFilterGraying());
        });
    }).finally(() => {
        // Fast paint: scan=0 returns only the current ("hint") config so the
        // sidebar renders instantly. Then run a full background scan so the
        // list shows every available configuration without blocking first paint.
        fetchAvailableConfigs({ scan: false }).finally(() => {
            fetchAvailableConfigs({ scan: true });
        });
    });
    // Bind filter functionality
    document.getElementById('total-tasks').parentElement.addEventListener('click', () => setTaskFilter('all'));
    document.getElementById('active-tasks').parentElement.addEventListener('click', () => setTaskFilter('active'));
    document.getElementById('completed-tasks').parentElement.addEventListener('click', (e) => { if (!e.target.classList.contains('btn-filter-completed')) setTaskFilter('completed'); });
    document.getElementById('error-tasks').parentElement.addEventListener('click', () => setTaskFilter('error'));
    const wrongDataCard = document.getElementById('wrong-data-stat-card');
    if (wrongDataCard) wrongDataCard.addEventListener('click', (e) => {
        if (e.target.closest('.btn-filter-wrong-data')) return;
        setTaskFilter(GT_ROLLOUT_MISMATCH_MODE ? 'state1_mismatch' : 'wrong_data');
    });
    document.getElementById('btn-completed-success').addEventListener('click', (e) => { e.stopPropagation(); setTaskFilter('completed_success'); });
    document.getElementById('btn-completed-fail').addEventListener('click', (e) => { e.stopPropagation(); setTaskFilter('completed_fail'); });
    const wrongTutorialBtn = document.getElementById('btn-wrong-data-tutorial');
    if (wrongTutorialBtn) wrongTutorialBtn.addEventListener('click', (e) => { e.stopPropagation(); setTaskFilter('wrong_data_tutorial'); });
    const wrongEvaluationBtn = document.getElementById('btn-wrong-data-evaluation');
    if (wrongEvaluationBtn) wrongEvaluationBtn.addEventListener('click', (e) => { e.stopPropagation(); setTaskFilter('wrong_data_evaluation'); });

    // No-Google-Drive checkbox: sync from URL and on change update URL + refetch
    const noGdriveCheckbox = document.getElementById('no-googledrive-checkbox');
    if (noGdriveCheckbox) {
        const cfg = getConfigFromURL();
        // Default to true (checked) when no URL param
        noGdriveCheckbox.checked = cfg.no_googledrive !== undefined ? cfg.no_googledrive : true;
        noGdriveCheckbox.addEventListener('change', () => {
            const config = getConfigFromURL();
            config.no_googledrive = noGdriveCheckbox.checked;
            updateURLWithConfig(config);
            fetchTasks();
            fetchRunningTime();
        });
    }

    // Auto-refresh the front page every 60 seconds (preserves expanded state via refreshPage()).
    setInterval(refreshPage, 60000);
    // Keep active run badges/order fresh without waiting for the heavier
    // page refresh or completion-summary scan.
    setInterval(refreshRunListStatus, RUN_LIST_STATUS_REFRESH_MS);
    setInterval(() => fetchActiveRuns({ forceRefresh: false }), ACTIVE_RUNS_REFRESH_MS);

    // Config sidebar toggle: click the gear button to show/hide, persist state in localStorage.
    const configSidebar = document.getElementById('config-sidebar');
    const configToggleBtn = configSidebar
        ? configSidebar.querySelector('.config-toggle-btn')
        : null;
    const mainContent = document.querySelector('.main-content');
    const updateSidebarLayout = () => {
        if (!configSidebar || !mainContent) return;
        const sidebarWidth = parseFloat(window.getComputedStyle(configSidebar).width);
        const resolvedWidth = Number.isFinite(sidebarWidth) ? sidebarWidth : 300;
        mainContent.style.marginLeft = configSidebar.classList.contains('collapsed')
            ? '0px'
            : `${resolvedWidth + 20}px`;
    };
    if (configSidebar && configToggleBtn) {
        // Restore last known state
        try {
            const stored = window.localStorage.getItem('osworld_config_sidebar_collapsed');
            if (stored === '1') {
                configSidebar.classList.add('collapsed');
            }
        } catch (e) {
            // localStorage may be unavailable; ignore and fall back to default
        }

        configToggleBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            configSidebar.classList.toggle('collapsed');
            updateSidebarLayout();
            try {
                const collapsed = configSidebar.classList.contains('collapsed') ? '1' : '0';
                window.localStorage.setItem('osworld_config_sidebar_collapsed', collapsed);
            } catch (err) {
                // Ignore storage errors; sidebar will just not persist
            }
        });
    }

    // Sidebar resize: drag right edge to change width, persist in localStorage.
    const resizeHandle = document.getElementById('sidebar-resize-handle');
    if (configSidebar && resizeHandle) {
        // Restore saved width
        try {
            const savedWidth = window.localStorage.getItem('osworld_sidebar_width');
            if (savedWidth) {
                const w = parseInt(savedWidth, 10);
                if (w >= 220 && w <= 600) {
                    configSidebar.style.width = w + 'px';
                }
            }
        } catch (e) {}

        let isResizing = false;
        resizeHandle.addEventListener('mousedown', (e) => {
            e.preventDefault();
            isResizing = true;
            resizeHandle.classList.add('dragging');
            configSidebar.style.transition = 'none';
        });
        document.addEventListener('mousemove', (e) => {
            if (!isResizing) return;
            let newWidth = e.clientX;
            if (newWidth < 220) newWidth = 220;
            if (newWidth > 600) newWidth = 600;
            configSidebar.style.width = newWidth + 'px';
            updateSidebarLayout();
        });
        document.addEventListener('mouseup', () => {
            if (!isResizing) return;
            isResizing = false;
            resizeHandle.classList.remove('dragging');
            configSidebar.style.transition = '';
            try {
                window.localStorage.setItem('osworld_sidebar_width', parseInt(configSidebar.style.width, 10));
            } catch (e) {}
        });
    }
    updateSidebarLayout();
    window.addEventListener('resize', updateSidebarLayout);

    // Bind delete config button
    const deleteConfigBtn = document.getElementById('delete-config-btn');
    if (deleteConfigBtn) {
        deleteConfigBtn.addEventListener('click', (e) => {
            e.preventDefault();
            deleteCurrentConfig();
        });
    }

    // Bind delete flag filter button
    const deleteFlagFilterBtn = document.getElementById('delete-flag-filter-btn');
    if (deleteFlagFilterBtn) {
        deleteFlagFilterBtn.addEventListener('click', (e) => {
            e.preventDefault();
            deleteSelectedFlagFilter();
        });
    }

    // Bind delete run button
    const deleteBtn = document.getElementById('delete-run-btn');
    if (deleteBtn) {
        deleteBtn.addEventListener('click', (e) => {
            e.preventDefault();
            deleteCurrentRun();
        });
    }

    // Run search: jump to a run by ID
    const runSearchInput = document.getElementById('run-search-input');
    const runSearchBtn = document.getElementById('run-search-btn');
    if (runSearchInput && runSearchBtn) {
        const doSearch = () => jumpToRunById(runSearchInput.value);
        runSearchBtn.addEventListener('click', doSearch);
        runSearchInput.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') doSearch();
        });
    }

    // Keyboard shortcuts for Previous/Next run: P / N (shift-insensitive)
    document.addEventListener('keydown', (e) => {
        // Ignore when typing in inputs/textareas to avoid interfering with forms.
        const tag = (e.target && e.target.tagName) ? e.target.tagName.toLowerCase() : '';
        if (tag === 'input' || tag === 'textarea' || e.target.isContentEditable) {
            return;
        }
        // Only handle unmodified keys (no Ctrl/Meta/Alt) so we don't clash with browser shortcuts.
        if (e.ctrlKey || e.metaKey || e.altKey) return;
        if (e.key === 'p' || e.key === 'P') {
            e.preventDefault();
            previousRun();
        } else if (e.key === 'n' || e.key === 'N') {
            e.preventDefault();
            nextRun();
        } else if (e.key === 'Delete' || e.key === 'Backspace') {
            e.preventDefault();
            deleteCurrentRun();
        } else if (e.key === '/') {
            e.preventDefault();
            const searchInput = document.getElementById('run-search-input');
            if (searchInput) {
                // Make sure sidebar is visible
                const sidebar = document.getElementById('config-sidebar');
                if (sidebar && sidebar.classList.contains('collapsed')) {
                    sidebar.classList.remove('collapsed');
                    updateSidebarLayout();
                    try { window.localStorage.setItem('osworld_config_sidebar_collapsed', '0'); } catch (_) {}
                }
                searchInput.focus();
                searchInput.select();
            }
        }
    });
});

let allTaskData = null;
let currentFilter = new URLSearchParams(window.location.search).get('filter') || 'all';
let availableConfigs = [];
let availableRuns = [];
let availableRunsConfigKey = null;
let availableRunsRequestSeq = 0;
let availableRunsLastAppliedSeq = 0;
let activeRunsRequestSeq = 0;
let configFetchRequestSeq = 0;
let tasksFetchRequestSeq = 0;
let activeRuns = [];
let selectedActiveRunKey = null;
const sidebarDataCache = new Map();
let currentConfig = null;
let currentRunId = null;
// Selected dataset (benchmark). Results live under results/<dataset>/... .
let currentDataset = (() => {
    const fromURL = new URLSearchParams(window.location.search).get('dataset');
    if (fromURL === 'OSWorld' || fromURL === 'ScienceBoard') return fromURL;
    try { return localStorage.getItem('selectedDataset') || 'OSWorld'; }
    catch (e) { return 'OSWorld'; }
})();
// Bumped by switchDatasetInPage(); GET responses from an older generation are dropped.
let datasetGeneration = 0;

// Single choke point: tag every /api/ request with the selected dataset so the
// backend scans results/<dataset>/... (OSWorld vs ScienceBoard). Avoids threading
// `dataset` through each individual fetch call site.
(function patchFetchWithDataset() {
    if (typeof window === 'undefined' || !window.fetch || window.__datasetFetchPatched) return;
    const _origFetch = window.fetch.bind(window);
    window.fetch = function (input, init) {
        let tagged = false;
        try {
            const url = typeof input === 'string' ? input : (input && input.url);
            if (url && url.indexOf('/api/') !== -1 && !/[?&]dataset=/.test(url)) {
                tagged = true;
                const sep = url.indexOf('?') === -1 ? '?' : '&';
                const newUrl = url + sep + 'dataset=' + encodeURIComponent(currentDataset || 'OSWorld');
                input = (typeof input === 'string') ? newUrl : new Request(newUrl, input);
            }
        } catch (e) { /* fall through to original fetch */ }
        const responsePromise = _origFetch(input, init);
        const method = ((init && init.method) || (input && input.method) || 'GET').toUpperCase();
        // Mutations (delete, clear-cache) always settle so their cleanup runs.
        if (!tagged || method !== 'GET') return responsePromise;
        // Client caches are keyed by config, which is shared across datasets, so
        // a read from before an in-page dataset switch must never land: leave it
        // pending (headers or body, success or error) instead of settling into
        // the new view. switchDatasetInPage() resets UI such a read would restore.
        const generation = datasetGeneration;
        const guard = promise => promise.then(
            value => (generation === datasetGeneration ? value : new Promise(() => {})),
            error => (generation === datasetGeneration ? Promise.reject(error) : new Promise(() => {}))
        );
        return guard(responsePromise.then(response => {
            for (const name of ['json', 'text']) {
                const read = response[name].bind(response);
                response[name] = () => guard(read());
            }
            return response;
        }));
    };
    window.__datasetFetchPatched = true;
})();

// Wire the dataset list: reflect the persisted value and, on change, reload
// so the whole sidebar + view rebuild for the newly selected dataset.
