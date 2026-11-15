function setTaskFilter(filter) {
    currentFilter = filter;
    // Persist filter in URL so it survives page refresh
    const url = new URL(window.location);
    if (filter && filter !== 'all') {
        url.searchParams.set('filter', filter);
    } else {
        url.searchParams.delete('filter');
    }
    window.history.replaceState({}, '', url);
    if (!allTaskData) return;
    renderTasks(allTaskData);
    // Highlight selected card and completed sub-buttons
    document.querySelectorAll('.stat-card').forEach(card => card.classList.remove('selected'));
    document.querySelectorAll('.btn-filter-completed').forEach(btn => btn.classList.remove('selected'));
    document.querySelectorAll('.btn-filter-wrong-data').forEach(btn => btn.classList.remove('selected'));
    if (filter === 'all') {
        document.getElementById('total-tasks').parentElement.classList.add('selected');
    } else if (filter === 'active') {
        document.getElementById('active-tasks').parentElement.classList.add('selected');
    } else if (filter === 'completed' || filter === 'completed_success' || filter === 'completed_fail') {
        document.getElementById('completed-stat-card').classList.add('selected');
        if (filter === 'completed_success') document.getElementById('btn-completed-success').classList.add('selected');
        else if (filter === 'completed_fail') document.getElementById('btn-completed-fail').classList.add('selected');
    } else if (filter === 'error') {
        document.getElementById('error-tasks').parentElement.classList.add('selected');
    } else if (filter === 'wrong_data' || filter === 'wrong_data_tutorial' || filter === 'wrong_data_evaluation' || filter === 'state1_mismatch') {
        const wrongDataCard = document.getElementById('wrong-data-stat-card');
        if (wrongDataCard) wrongDataCard.classList.add('selected');
        if (filter === 'wrong_data_tutorial') {
            const btn = document.getElementById('btn-wrong-data-tutorial');
            if (btn) btn.classList.add('selected');
        } else if (filter === 'wrong_data_evaluation') {
            const btn = document.getElementById('btn-wrong-data-evaluation');
            if (btn) btn.classList.add('selected');
        }
    }
}

// Update statistics info
function updateStatistics(data) {
    const {
        totalTasks,
        activeTasks,
        completedTasks,
        errorTasks,
        wrongDataTasks,
        totalScore,
    } = summarizeTaskData(data, { mismatchMode: GT_ROLLOUT_MISMATCH_MODE });

    // Cache for re-counting after GT mode toggle without waiting for next fetch.
    window.__latestTaskData = data;

    document.getElementById('total-tasks').textContent = totalTasks;
    document.getElementById('active-tasks').textContent = activeTasks;
    document.getElementById('completed-tasks').textContent = completedTasks;
    document.getElementById('error-tasks').textContent = errorTasks;
    const wrongDataCountEl = document.getElementById('wrong-data-tasks');
    if (wrongDataCountEl) wrongDataCountEl.textContent = wrongDataTasks;

    syncCurrentRunListEntry({
        completedCount: completedTasks,
        totalCount: totalTasks,
        isRunning: activeTasks > 0,
    });

    // Update score display with formatted score and accuracy percentage
    const scoreDisplay = document.getElementById('score-display');
    if (completedTasks > 0) {
        const scoreFormatted = totalScore.toFixed(2);
        const averageScore = totalScore / completedTasks;
        const accuracyPercentage = (averageScore * 100).toFixed(1);
        scoreDisplay.innerHTML = `<span>${scoreFormatted}</span> / <span>${completedTasks}</span> <span class="accuracy-percentage">(${accuracyPercentage}%)</span>`;
    } else {
        scoreDisplay.innerHTML = '<span>0.00</span> / <span>0</span> <span class="accuracy-percentage">(0.0%)</span>';
    }

    // Highlight the currently selected statistics card and completed sub-buttons
    document.querySelectorAll('.stat-card').forEach(card => card.classList.remove('selected'));
    document.querySelectorAll('.btn-filter-completed').forEach(btn => btn.classList.remove('selected'));
    document.querySelectorAll('.btn-filter-wrong-data').forEach(btn => btn.classList.remove('selected'));
    if (currentFilter === 'all') {
        document.getElementById('total-tasks').parentElement.classList.add('selected');
    } else if (currentFilter === 'active') {
        document.getElementById('active-tasks').parentElement.classList.add('selected');
    } else if (currentFilter === 'completed' || currentFilter === 'completed_success' || currentFilter === 'completed_fail') {
        document.getElementById('completed-stat-card').classList.add('selected');
        if (currentFilter === 'completed_success') document.getElementById('btn-completed-success').classList.add('selected');
        else if (currentFilter === 'completed_fail') document.getElementById('btn-completed-fail').classList.add('selected');
    } else if (currentFilter === 'error') {
        document.getElementById('error-tasks').parentElement.classList.add('selected');
    } else if (currentFilter === 'wrong_data' || currentFilter === 'wrong_data_tutorial' || currentFilter === 'wrong_data_evaluation' || currentFilter === 'state1_mismatch') {
        const wrongDataCard = document.getElementById('wrong-data-stat-card');
        if (wrongDataCard) wrongDataCard.classList.add('selected');
        if (currentFilter === 'wrong_data_tutorial') {
            const btn = document.getElementById('btn-wrong-data-tutorial');
            if (btn) btn.classList.add('selected');
        } else if (currentFilter === 'wrong_data_evaluation') {
            const btn = document.getElementById('btn-wrong-data-evaluation');
            if (btn) btn.classList.add('selected');
        }
    }
}

function renderTasks(data) {
    const container = document.getElementById('task-container');
    container.innerHTML = '';
    const filteredData = filterTaskDataByFilter(data, currentFilter);
    if (Object.keys(filteredData).length === 0) {
        container.innerHTML = '<div class="no-tasks"><i class="fas fa-info-circle"></i> No tasks at the moment</div>';
        return;
    }

    Object.entries(filteredData).forEach(([taskType, tasks]) => {
        const taskSummary = summarizeTaskList(tasks);
        const runningCount = taskSummary.activeTasks;
        const completedCount = taskSummary.completedTasks;
        const errorCount = taskSummary.errorTasks;

        // Create the task type card
        const typeSection = document.createElement('div');
        typeSection.className = 'task-type';

        // Create header with task type name and statistics
        const typeHeader = document.createElement('div');
        typeHeader.className = 'task-type-header';

        // Get category stats for this task type
        const stats = categoryStats[taskType] || {};

        typeHeader.innerHTML = `
            <span class="task-type-name"><i class="fas fa-layer-group"></i> ${taskType}</span>
            <div class="task-type-stats">
                ${errorCount > 0 ? `<span class="task-stat error"><i class="fas fa-exclamation-circle"></i> ${errorCount} error</span>` : ''}
                <span class="task-stat"><i class="fas fa-tasks"></i> ${tasks.length} total</span>
                <span class="task-stat running"><i class="fas fa-running"></i> ${runningCount} active</span>
                <span class="task-stat completed"><i class="fas fa-check-circle"></i> ${completedCount} completed</span>
                ${stats.total_score ? `<span class="task-stat score"><i class="fas fa-star"></i> ${stats.total_score} total score</span>` : ''}
                ${stats.avg_steps ? `<span class="task-stat steps"><i class="fas fa-chart-line"></i> ${stats.avg_steps} avg steps</span>` : ''}
            </div>
        `;
        typeSection.appendChild(typeHeader);

        // Create container for task cards
        const tasksContainer = document.createElement('div');
        tasksContainer.className = 'tasks-container';

        // Set default collapsed state
        typeSection.classList.add('collapsed');
        tasksContainer.setAttribute('aria-hidden', 'true');

        if (tasks.length === 0) {
            const noTasks = document.createElement('div');
            noTasks.className = 'no-tasks';
            noTasks.innerHTML = '<i class="fas fa-info-circle"></i> No Tasks Available';
            tasksContainer.appendChild(noTasks);
        } else {
            // Add scrolling for large task lists
            if (tasks.length > 10) {
                tasksContainer.style.maxHeight = '600px';
                tasksContainer.style.overflowY = 'auto';
            }

            tasks.forEach(task => {
                const taskCard = document.createElement('div');
                taskCard.className = 'task-card';
                // Add data attributes for later updates
                taskCard.setAttribute('data-task-id', task.id);
                taskCard.setAttribute('data-task-type', taskType);

                const taskHeader = document.createElement('div');
                taskHeader.className = 'task-header';

                const taskTitle = document.createElement('div');
                taskTitle.className = 'task-title';
                taskTitle.innerHTML = `<i class="fas fa-tasks"></i> Task ID: ${task.id}`;
                taskHeader.appendChild(taskTitle);

                const taskStatus = document.createElement('div');
                taskStatus.className = 'task-status';
                const { statusClass, statusIcon } = getTaskStatusPresentation(task.status.status);

                taskStatus.classList.add(statusClass);
                taskStatus.innerHTML = `<i class="fas ${statusIcon}"></i> ${task.status.status}`;
                taskHeader.appendChild(taskStatus);
                taskCard.appendChild(taskHeader);

                const taskInstruction = document.createElement('div');
                taskInstruction.className = 'task-instruction';
                taskInstruction.innerHTML = `<strong><i class="fas fa-info-circle"></i> Instruction:</strong> ${task.instruction}`;
                taskCard.appendChild(taskInstruction);

                const taskProgress = document.createElement('div');
                taskProgress.className = 'task-details';

                const _isActiveTask = ACTIVE_TASK_STATUSES.has(task.status.status);
                if (task.status.progress > 0 || _isActiveTask) {
                    const progressText = document.createElement('div');
                    progressText.innerHTML = `<i class="fas fa-chart-line"></i> Progress: ${task.status.progress}/${task.status.max_steps} step(s)`;
                    taskProgress.appendChild(progressText);

                    const progressBar = document.createElement('div');
                    progressBar.className = 'progress-bar';
                    const progressFill = document.createElement('div');
                    progressFill.className = 'progress-fill';
                    const percentage = (task.status.progress / task.status.max_steps) * 100;
                    progressFill.style.width = `${percentage}%`;
                    progressBar.appendChild(progressFill);
                    taskProgress.appendChild(progressBar);

                    const progressPercentage = document.createElement('div');
                    progressPercentage.className = 'progress-percentage';
                    progressPercentage.textContent = `${Math.round(percentage)}%`;
                    taskProgress.appendChild(progressPercentage);
                }

                if (task.status.last_update) {
                    const timestamp = document.createElement('div');
                    timestamp.className = 'timestamp';
                    timestamp.innerHTML = `<i class="far fa-clock"></i> Last Update: ${task.status.last_update}`;
                    taskProgress.appendChild(timestamp);
                }

                if (task.status.result) {
                    const resultDiv = document.createElement('div');
                    resultDiv.className = 'task-result';
                    resultDiv.innerHTML = `<strong><i class="fas fa-flag-checkered"></i> Result:</strong> ${task.status.result}`;
                    taskProgress.appendChild(resultDiv);
                }

                taskCard.appendChild(taskProgress);

                if (task.status.status !== 'Not Started') {
                    taskCard.style.cursor = 'pointer';
                    taskCard.addEventListener('click', () => {
                        const config = getConfigFromURL();
                        const params = new URLSearchParams();
                        params.set('dataset', currentDataset || 'OSWorld');
                        if (config.action_space) params.set('action_space', config.action_space);
                        if (config.observation_type) params.set('observation_type', config.observation_type);
                        if (config.model_name) params.set('model_name', config.model_name);
                        // Include run_id so task detail loads from correct run folder
                        if (config.run_id || currentRunId) {
                            params.set('run_id', config.run_id || currentRunId);
                        }
                        if (config.no_googledrive === false) params.set('no_googledrive', '0');
                        // Include current filter so Prev/Next Task on detail page respect it
                        if (currentFilter && currentFilter !== 'all') {
                            params.set('filter', currentFilter);
                        }

                        const urlBase = params.toString() ?
                            `/task/${taskType}/${task.id}?${params.toString()}` :
                            `/task/${taskType}/${task.id}`;
                        // When opening a task detail from the main page, jump directly to the Instruction box.
                        const url = `${urlBase}#nav-instruction`;
                        window.location.href = url;
                    });
                }
                tasksContainer.appendChild(taskCard);
            });
        }
        typeSection.appendChild(tasksContainer);

        // Toggle collapse when clicking on the header
        typeHeader.addEventListener('click', (event) => {
            // Prevent toggling when clicking task cards
            if (!event.target.closest('.task-card')) {
                typeSection.classList.toggle('collapsed');

                // Set appropriate aria attributes for accessibility
                const isCollapsed = typeSection.classList.contains('collapsed');
                tasksContainer.setAttribute('aria-hidden', isCollapsed);

                // Update session storage with current expanded state
                const expandedTaskTypes = [];
                document.querySelectorAll('.task-type').forEach(section => {
                    if (!section.classList.contains('collapsed')) {
                        const typeName = section.querySelector('.task-type-name').textContent.trim();
                        expandedTaskTypes.push(typeName);
                    }
                });
                sessionStorage.setItem('expandedTaskTypes', JSON.stringify(expandedTaskTypes));
            }
        });

        // Check if this task type was expanded before refresh
        const expandedTaskTypes = JSON.parse(sessionStorage.getItem('expandedTaskTypes') || '[]');
        if (expandedTaskTypes.includes(taskType)) {
            typeSection.classList.remove('collapsed');
            tasksContainer.setAttribute('aria-hidden', 'false');
        }

        container.appendChild(typeSection);
    });
}
