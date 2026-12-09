# CUDA qualification on RTX Spark N1X

A single RTX Spark N1X ran Qwen inference, synthetic nanoGPT and MLP fits, and a
six-trial campaign through the installed swarm CLI. The worker used Ubuntu 26.04.1
under WSL2 on Windows ARM64, driver 621.14, Python 3.14.4, and the locked
PyTorch 2.15.0+cu132. Its CUDA capability was 12.1. A GPU matrix product and
backpropagation matched all 32 CPU reference values exactly.

## Reproduce

Use the task revision containing this benchmark on the worker. Install the locked Torch extra and keep
the virtual environment active for each command.

~~~sh
uv sync --locked --no-dev --extra torch
. .venv/bin/activate
export PYTHONPATH="$PWD"
research swarm run benchmarks/nanogpt-cuda.yaml --db .research/nanogpt-cuda.sqlite
for task in mlp nanogpt; do
  for seed in 11 23 47; do
    python -m benchmarks "$task" --device cuda --size small --budget 12 --seed "$seed"
  done
done
~~~

Use one GPU job at a time. The YAML binds the local backend to `cuda:0` and
passes `--device cuda` to the workload. The calibrated benchmark rejects a
static local CPU or MPS worker binding before it spends a calibration look or
submits a CUDA trial. An initial configuration omitted the
backend binding. All six child attempts failed with CUDA masked. The corrected
campaign used a new identity and preserved the failed queue. It completed six
of six attempts, lost zero, and stopped at 72 search-work units. It selected
Adam at constant learning rate 0.02 with confirmed loss **2.029916**. Its search
loss was 2.000886. The lowest search loss was 1.988357, but that recipe failed
the selection panel. Keep the queue and matching panel study together for
resume. Use a new study when the scorer or protocol changes.

A fresh run at `d67cb4e` completed in 30.96 s with the same six attempts and
confirmed loss of 2.029916. The 23 device-wide samples from `nvidia-smi`
peaked at 7% utilization and 832 MiB used. One-second sampling can miss short
training bursts. A second CLI process resumed the same queue and study. The
journal stayed at 40 events, with 18 calibration looks, six search looks, 18
selection looks and three confirmations. Before the selection checkpoint,
resuming consumed six additional selection looks.

### Where the six-trial campaign spends its time

A second fresh queue and study ran the same small v1 workload on the same
WSL2 GPU, with seed 11, one worker and 72 search-work units. Both runs finished
all six attempts. The six recipes and search scores matched exactly, as did
all 45 ordered panel records (role, recipe, seed and score).

| Elapsed seconds | Original run | Fresh run |
| --- | ---: | ---: |
| CLI launch to exit | 30.96 | 33.81 |
| Queue creation to final panel checkpoint | 27.53 | 30.17 |
| Queue creation to calibration event | 3.67 | 4.84 |
| Sum of six workload-started to finished intervals | 22.12 | 22.49 |

The last two rows are parts of the queue interval. Each attempt interval
includes child startup, training and completion reporting. To measure those
intervals in a saved queue, bind `:campaign` to its campaign ID in this query.

~~~sql
SELECT start.attempt_id, finish.at - start.at AS seconds
FROM swarm_events AS start
JOIN swarm_events AS finish USING (campaign_id, attempt_id)
WHERE start.campaign_id = :campaign AND start.kind = 'workload_started'
  AND finish.kind = 'finished'
ORDER BY start.id;
~~~

To isolate process startup, two pairs replayed the same six **search** recipes,
in order, outside the queue. Each fit used the benchmark scorer, its recorded
seed and fidelity, and a freshly initialized model. Six separate Python
processes took **31.05 and 25.82 s**. One Python process for all six fits took
**5.19 and 5.27 s**. The second pair reversed the run order. All 24 losses
matched the archive exactly. These timings exclude proposals and panel
decisions. In four additional fresh processes, the first fit after task setup
and CUDA synchronization took 2.28–3.57 s. The next two took 30–50 ms each.

For quick synthetic recipe comparisons, the existing benchmark CLI runs its
greedy search and panels in one interpreter. Start with an unused study path.

~~~sh
python -m benchmarks nanogpt --device cuda --size small --strategy greedy \
  --budget 6 --seed 11 --study .research/greedy-profile.sqlite
~~~

This command took 6.96 s with six successful trials and confirmed loss
2.041658. Greedy nominated one finalist after search. The swarm considered
challengers during search and recorded more selection and confirmation looks.
Use the swarm CLI for worker isolation, recovery and promotion testing.

### Bounded queue polling

On this ARM64 WSL2 worker, the median SQLite budget refresh fell from 0.129 to
0.096 ms for six admitted trials and from 4.841 to 0.632 ms for 1,000. Each
trial had a 1 KiB text payload. The comparison used one warm database per size,
31 alternating pairs, fidelities cycling through 0.33, 0.5 and 1.0, and 12 work
units per full fit. Both paths returned the same trial IDs and reserved 44 and
7,330 work units respectively. These timings cover one scheduler poll.

### Qwen inference

Use the existing Qwen3 4B Instruct 2507 Q4_K_M GGUF. The runner checks its
SHA-256 before loading. The measured llama.cpp build was `b12855` for Ubuntu
ARM64 CUDA 13.5. Its CUDA backend loaded the cuBLAS and CUDA runtime libraries
installed by the locked Torch extra. Set `SERVER` and `MODEL` to the local
binary and model paths. Make `nvidia-smi` available on PATH.

~~~sh
export LD_LIBRARY_PATH="$(python -c 'import sysconfig; print(sysconfig.get_path("purelib") + "/nvidia/cu13/lib")'):/usr/lib/wsl/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
python -m benchmarks.qwen_inference --server "$SERVER" --model "$MODEL" --panel tuning
python -m benchmarks.qwen_inference --server "$SERVER" --model "$MODEL" --panel tuning --ubatch 1024
python -m benchmarks.qwen_inference --server "$SERVER" --model "$MODEL" --panel tuning --constrained
python -m benchmarks.qwen_inference --server "$SERVER" --model "$MODEL" --panel confirmation --constrained
python -m benchmarks.qwen_inference --server "$SERVER" --model "$MODEL" --panel confirmation
~~~

Each arm starts a private loopback server, checks full CUDA offload (37/37 layers),
records startup and its first request, then sends 20 serial warm requests. It uses
context 4096, one slot, batch 2048, zero temperature and disabled prompt reuse.
Each input is a synthetic 64-row lookup table. The answer is ten words and must
match exactly after stripping exterior whitespace. The optional grammar specifies
the vocabulary and length. The table and target key determine the correct sequence.

TTFT is client time to the first nonempty text chunk after sending the formatted
prompt. End-to-end request latency includes generation through the final stream
event. Neither includes local template rendering. Throughput divides total engine
tokens by total engine time for each phase. p95 is the nearest rank. Device-wide
memory was sampled every 250 ms. Startup includes model initialization and
server warmup with a recently hashed GGUF in the OS page cache.

| Panel | Microbatch | Output | Exact | Median / p95 TTFT, ms | p95 latency, ms | Prefill / decode, tok/s | Peak MiB |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| Tuning | 512 | Free | 0/20 | 297 / 309 | 619 | 5,281 / 82.7 | 3,400 |
| Tuning | 1,024 | Free | 0/20 | 297 / 315 | 642 | 5,135 / 80.9 | 3,488 |
| Tuning | 512 | Grammar | 15/20 | 312 / 338 | 542 | 4,842 / 79.4 | 3,400 |
| Confirmation | 512 | Grammar | 17/20 | 307 / 318 | 489 | 4,810 / 80.8 | 3,400 |
| Confirmation | 512 | Free | 1/20 | 299 / 324 | 952 | 5,068 / 80.7 | 3,400 |

Use microbatch 512 for this serial workload. Larger microbatches consumed another
88 MiB without improving p95. On confirmation, constrained responses generated
11–14 tokens versus 11–48 for free output. The shorter responses account for
much of the latency gain. All 20 free tuning answers contained the expected
phrase inside extra text. The grammar enforces shape and still chose incorrect
words on three confirmation cases. Keep a content check for structured output.
Startup took 2.04–2.96 s across arms. The first request TTFT was 242–293 ms.

[Measured llama.cpp release](https://github.com/ggml-org/llama.cpp/releases/tag/b12855) ·
[Server protocol](https://github.com/ggml-org/llama.cpp/blob/9a278b02b83d476d7c9758c8c91e32392f896e66/tools/server/README.md)

### Synthetic training

Each v1 arm used the same starting recipe and 12 search trials per seed. The
calibration, selection and confirmation stages were separate. These are the
selected recipes' **confirmed** scores. Lower nanoGPT loss and higher MLP
accuracy are better.

| Seed | nanoGPT random | nanoGPT greedy | MLP random | MLP greedy |
| ---: | ---: | ---: | ---: | ---: |
| 11 | 2.027119 | 2.026311 | 0.937500 | 0.914063 |
| 23 | 2.029916 | 2.029104 | 0.929688 | 0.929688 |
| 47 | 2.042664 | 2.188204 | 0.914063 | 0.937500 |

All 144 baseline search trials succeeded. nanoGPT consumed seven confirmation
looks across the three seeds, one above the study's advisory limit. MLP consumed
five. Device utilization averaged 2.1–3.4% per CLI invocation, with a requested
300 ms sampling interval and including process startup. These small fits exercise the search
and scoring paths. A production-size throughput or utilization target still
needs a representative workload and a dedicated measurement window.

A warmed small nanoGPT fit showed 857 CUDA runtime kernel launches and 34 stream
synchronizations in the CPU trace. Device-level profiler event times were
unavailable. Drawing minibatch indices in the same seeded CPU order and copying
them once per fit reduced median paired time by 14.0% in 12 alternating pairs.
On four fresh training seeds it reduced median time by 12.8% over 12 small-fit
pairs, with identical losses in every pair. Four full-fit pairs gave a 2.9%
median reduction with two wins. The MLP pilot gave a 2.8% median regression.
Only nanoGPT uses the batched index transfer. Replaying all three search seeds
against a fresh study reproduced all 72 search scores and six held-out decisions
exactly.

[Measurements and search histories](results/rtx-spark-small.jsonl) ·
[Search and panel protocol](README.md#calibration-and-held-out-decisions)
