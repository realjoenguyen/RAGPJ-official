"""Helper modules for the GTA1 multi-env runner.

Submodules:
    aws_utils   — AWS instance lifecycle (terminate, register/unregister)
    cli_args    — argparse config() for run_multienv_gta1
    worker      — Worker process functions (task processing, env management)
    preflight   — Pre-flight validation helpers
    rag_utils   — RAG / tutorial lookup helpers
    resume_utils — Resume-run validation
    task_selection — Task ID parsing and resolution
"""
