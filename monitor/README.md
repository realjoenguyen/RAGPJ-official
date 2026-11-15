# OSWorld Monitor

A web-based monitoring dashboard for OSWorld tasks and executions.

## Overview

This monitor provides a visual interface to track the status, progress, and results of OSWorld tasks. It allows you to:

- View all tasks grouped by type
- Monitor task execution status in real-time
- See detailed execution steps with screenshots and videos
- Check task results

> Important! Make sure you run the monitor after the main runner has started executing tasks. Otherwise, it may cause issues when executing tasks.

## Configuration

The monitor can be configured by editing the `.env` file in the monitor directory. The following variables can be customized:

| Variable | Description | Default Value |
|----------|-------------|---------------|
| TASK_CONFIG_PATH | Path to the task list file, e.g. `evaluation_examples/test_all.json` | ../evaluation_examples/test.json (not shipped; set this) |
| EXAMPLES_BASE_PATH | Base path for example files. The default resolves each task through `OSTutorial/tasks/examples` (ours) and then `benchmarks/OSWorld_OG/evaluation_examples/examples` (upstream). Any other path is used alone. | ../evaluation_examples/examples |
| RESULTS_BASE_PATH | Base path for storing results | ../results |
| ACTION_SPACE | Action space type (e.g., pyautogui, keyboard) | pyautogui |
| OBSERVATION_TYPE | Type of observation (e.g., screenshot, video) | screenshot |
| MODEL_NAME | Model directory name under the results tree | Qwen2.5-VL-72B-Instruct-AWQ_GTA1-7B |
| MAX_STEPS | Maximum steps to display for a task | 150 |
| FLASK_PORT | Port for the web server | 9090 |
| FLASK_HOST | Host address for the web server | 0.0.0.0 |
| FLASK_DEBUG | Enable debug mode (true/false) | false |
| MONITOR_AVAILABLE_RUNS_CACHE_TTL_ACTIVE | Refresh cadence (seconds) for an active run's `completed/total` count on the run list. The count is recomputed by a full per-task scan at most once per window and served from cache in between; a server-side high-water mark keeps it from moving backward. Raise to e.g. `300` for a 5-minute cadence. | 60 |
| MONITOR_AVAILABLE_RUNS_CACHE_TTL_IDLE | Cache TTL (seconds) for completed/idle runs' counts (they don't change). | 300 |

For example:
```bash
# .env
TASK_CONFIG_PATH=../evaluation_examples/test_all.json
EXAMPLES_BASE_PATH=../evaluation_examples/examples
RESULTS_BASE_PATH=../results
ACTION_SPACE=pyautogui
OBSERVATION_TYPE=screenshot
MODEL_NAME=Qwen2.5-VL-72B-Instruct-AWQ_GTA1-7B
MAX_STEPS=150
FLASK_PORT=9090
FLASK_HOST=0.0.0.0
FLASK_DEBUG=true
```

## Running with Docker

The recommended way to run the monitor is using Docker with the provided Docker Compose configuration.

### Prerequisites

- Docker and Docker Compose installed on your system
- OSWorld repository cloned to your local machine
- Environment variables set in the `.env` file

### Starting the Monitor

1. Navigate to the monitor directory:
   ```bash
   cd /path/to/OSWorld/monitor
   ```

2. Edit the `.env` file if you need to customize any settings.

3. Build and start the Docker container. The container mounts the whole repo at `/app`, the task list at `/config/test.json` and the results at `/results`:
   ```bash
   docker-compose up -d
   ```

4. Access the monitor in your web browser at:
   ```
   http://{your-ip-address}:{FLASK_PORT}
   ```

### Stopping the Monitor

To stop the monitor:
```bash
docker-compose down
```

### Viewing Logs

To view the monitor logs:
```bash
docker-compose logs -f
```

## Running Without Docker

If you prefer to run the monitor directly, make sure you have created a .env file with the necessary configurations. You will also need to install the required Python packages.

1. Install the required Python packages:
   ```bash
   pip install -r requirements.txt
   ```

2. Start the monitor:
   ```bash
   python main.py
   ```

## Features

- **Task Overview**: View all tasks with their status, progress, and basic information
- **Task Filtering**: Filter tasks by status (all, active, completed)
- **Task Details**: Detailed view of each task showing step-by-step execution
- **Screenshots**: View screenshots captured during task execution
- **Run totals**: a run shows `done/total`. A ScienceBoard run (no `task_ids`)
  takes its total from the ScienceBoard tasks dir (its `test_all_meta_path`),
  filtered by `domain`, so a partial run shows e.g. `114/169`.
- **Flag filter**: a flag with fewer than 3 completed runs
  (`MIN_COMPLETED_FLAG_RUNS`) is red, counted under the active arg filters; a
  flag with no completed run in that scope shows red with 0.
- **Delete This Filter**: moves every run with the selected flag (arg filters
  ignored) to trash through `/api/delete-run`, one run at a time. The confirm
  dialog marks runs hidden by arg filters and incomplete runs (a launching run
  has no worker markers, so the server cannot refuse it). Running runs are
  skipped and listed in the result alert; the page then reloads.

## Troubleshooting

If you encounter issues:

1. Check the logs for errors
2. Verify the paths in `.env` file point to valid directories
3. Ensure the Docker daemon is running (if using Docker)
4. Check that the port is not already in use by another application
5. Make sure you set the security group rules to allow access to the specified port

## Mirrored runs

Run dirs holding a `.hpc_mirror` marker (copies of runs mirrored from another
site) are hidden from the run list, latest run and active runs.

## Active runs

Active runs (`/api/active-runs`) are cached for `MONITOR_ACTIVE_RUNS_CACHE_TTL`
seconds (default 15). Once the cache is stale, the monitor returns it at once
and rescans in a background thread, so a slow scan never blocks a page
load. `force_refresh=1` still scans inline. The scan checks each run's worker
PIDs over ssh, one probe per run, all runs in parallel.

The Active Runs list shows runs from every dataset. Clicking a run from
another dataset (OSWorld vs ScienceBoard) switches the dataset in the page,
without a reload: it clears the client caches and drops responses still in
flight for the old dataset, since cache keys do not include the dataset.
