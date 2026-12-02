@echo off
REM IPEX-LLM Ollama (Intel Arc GPU) tuned for paragraph translation.
REM NUM_PARALLEL must stay 1: with 2+ concurrent requests this IPEX-LLM build returns
REM garbage tokens for some of them (tested 2026-11), and it is barely faster anyway.
REM Paragraphs are short, so 4096 context is plenty and saves GPU memory.
set OLLAMA_DIR=%LOCALAPPDATA%\ollama-ipex-llm
cd /d "%OLLAMA_DIR%"
set OLLAMA_NUM_GPU=999
set OLLAMA_INTEL_GPU=1
set ZES_ENABLE_SYSMAN=1
set ONEAPI_DEVICE_SELECTOR=level_zero:0
set SYCL_CACHE_PERSISTENT=1
set SYCL_PI_LEVEL_ZERO_USE_IMMEDIATE_COMMANDLISTS=1
set no_proxy=localhost,127.0.0.1
set OLLAMA_HOST=127.0.0.1:11434
set OLLAMA_NUM_PARALLEL=1
set OLLAMA_CONTEXT_LENGTH=4096
set OLLAMA_KEEP_ALIVE=30m
echo Starting IPEX-LLM Ollama for Paper Translator (parallel=1, ctx=4096)...
ollama.exe serve
