# Ascend 310P 实机 Harness

在目标服务器或已挂载设备的 Linux 容器执行。需要可访问的 310P、匹配的驱动和 CANN 开发环境（含 Ascend C、bisheng、ACL 头文件和库）、g++、Python 3.9+ 和 NumPy。只有采集硬件计数器时需要 msprof。示例直接编译 .asc 和 C++，无需 PyTorch、torch_npu、CMake、模型权重或联网。已验证环境为 310P3、aarch64 和 CANN 9.2.1，其他组合先用 doctor 和样例测试。

## 首次运行

进入可写的项目目录。K 指向完整 Skill。按本机部署方式 source CANN 环境脚本，使 ASCEND_HOME_PATH 或 ASCEND_TOOLKIT_HOME、PATH、LD_LIBRARY_PATH 有效。不要在安装目录存放业务数据。

```bash
K="${CODEX_HOME:-$HOME/.codex}/skills/kernel-design-agent"
H="$K/references/hardware/ascend310p/harness"
python3 -B "$H/kda.py" doctor --device 0
python3 -B "$H/kda.py" init my-kernel
python3 -B "$H/kda.py" run ref --project my-kernel --device 0
python3 -B "$H/kda.py" run opt --project my-kernel --variant wide --parent ref --device 0
python3 -B "$K/scripts/experiment.py" compare experiments/ref experiments/opt
python3 -B "$K/scripts/experiment.py" replay experiments/opt
```

若当前目录为仓库根目录，只需将首行替换为 `K="$PWD/skills/kernel-design-agent"`。省略 --project 直接跑内置示例。init 拒绝覆盖已有目录。每次 run 和 probe 要换新名字。用 --root 指向共享实验目录。项目里的 reference.py 和内核会真实执行，只运行可信源码。

完整自测只需运行 `python3 -B "$H/selftest.py" --device 0`。它在实验目录新建示例副本，编译两组 tile、校验和比较、故意删除状态写回触发拒绝、跑正常与旁路事件计时。末尾 PASS 表示这一流程通过。用 --msprof 追加计数器采集，原始 CSV 保留在诊断目录。安装目录保持只读。

## 改成自己的算子

先复制示例，建立最小可信参考。以下三份文件只在新项目内改。保留上次成功的目录。

1. [config.json](starter/config.json) 定义负载、精度和编译变体。requests 为每窗总路数，micro_batch 为单次提交上限，最后一批传实际数量，blocks 是启动核数。steps 是参考和精度回灌步数，windows 是正式计时窗数。warmup 只用于性能和诊断。cases 的第一项用于计时。seed 与输入生成保持稳定。variants 提供不同整型编译宏。加新候选无须改动通用适配器。
2. [reference.py](starter/reference.py) 的 inputs 返回 x[steps,N,X]、初态 h[N,H]、常量 w[W]。step 计算每个时刻的参考输出 y[N,Y] 和新状态。默认递归参考保留 FP32 精度，输入按真实接口量化。views 将逻辑输出和状态逐项命名，返回字典，键集合必须与 checks_per_tensor 相等。若多个张量打包在一段内存中，按真实偏移还原各项并剔除填充。每个有意义的输出和状态都应有独立检查。
3. [kernel.asc](starter/kernel.asc) 实现计算，保留 launch 的主机 ABI。参数依次是流、当前批输入、当前批可写状态、常驻权重、当前批输出、临时区、真实批量、核数和诊断开关。状态默认原地推进。每个 batch 内索引从零开始。附加头文件放在项目 include/ 下，用相对路径包含。KDA_X_BYTES、KDA_STATE_BYTES、KDA_Y_BYTES 是每行的物理字节数，KDA_WEIGHTS_BYTES 为整份权重字节数。用 static_assert 将它们与设备布局核对。每个变体的读写范围、核数和尾块由内核负责。

layout 给每个槽配置 [dtype, 元素数]，按物理大小对齐到 32 字节，逻辑长度与步长可不同。支持 float16、float32、int32、int8、uint8 和 uint16。无权重或无状态时对应宽度填 0，参考返回匹配的空数组，删除无关 checks_per_tensor 和 views 项，内核不访问这些槽。workspace_bytes 是整次启动共享的字节数，按核使用时自行分区。只在进程启动后清零一次，不可假定每一批都为零。

## 验证与计时

- 编译前 doctor 核对工具链、逻辑设备和实际 SoC。每次独立构建并保存源码、副本摘要和真实命令。计时前检查运行产物与输入数据。只用逻辑序号选择 ACL 设备，跨容器映射不同时用同一个 --device-key 和共享 --root 协调同一张物理卡。此锁不能阻止其他工具占卡。
- 每个 case 分别用原顺序与换序后另一批量执行，连续回灌、逐步还原请求顺序。每个逻辑张量分别查有限性和配置指定的 mse、max_abs 上限、cos 下限。两边皆零时余弦取 1，仅单边为零时取 0。两种调度的每项结果还须逐位一致。适用于请求独立且换批不改变计算次序的确定性内核。若产品要求不同，先按契约定制校验逻辑。
- 性能计时用 [runner.cpp](runner.cpp) 原生单流基线。权重与初态预装，热身后重置初态，每窗从已备好的锁页输入到 H2D、计算、输出 D2H 和流同步完成。逐批同步并累计时间，输入沿 steps 循环，状态跨窗连续推进。return_state=true 时每窗加上完整状态回传，false 时状态只在精度阶段回读。计时不含生成输入、主机预处理和初次分配。需要多流、按 ID 开关流、跨批耦合、自定义权重加载或不同计时边界时应修改项目私有的 runner 和适配器副本。
- 检查窗口覆盖真实序列长度。steps 很短时，性能长跑不能代替同长度的精度验证。未设置 deadline_ms 时报告 measured。要判断时限，同时设置 deadline_ms 与 max_misses。验证失败或超时数超过上限返回非零。保留所有原始完成时间，不丢弃超时窗。

## 诊断和证据

```bash
python3 -B "$H/kda.py" probe full --project my-kernel --cut 0
python3 -B "$H/kda.py" probe skip --project my-kernel --cut 1
python3 -B "$H/kda.py" probe counters --project my-kernel --msprof
```

示例的 cut=1 仅跳过乘法。自定义内核需自己实现分段和旁路。probe 不走验收，ACL 事件只夹住内核，用结束事件同步后读取，按实际 batch 输出设备中位毫秒。msprof 额外记录原始报告。单算子调用且条数能对齐时，跳过热身并按批量汇总可识别的流水计数器，单位为微秒。正式计时不启用事件和 profiler。

| 路径（相对某次实验目录） | 内容 |
|---|---|
| build.log、build.json、contract.json、run.json | 编译命令、产物摘要、实际配置和父版 |
| metrics.json、validation.json | 逐 case、时间步、路径和逻辑张量的误差及通过情况 |
| check-*/、remap-*/ | 原始输入、输出、状态和日志。可能含敏感数据，留在本地 |
| bench/timings.csv、windows.jsonl、summary.json | 每批时刻、每窗证据、分位数与可选时限判断 |
| diagnostic/timings.csv、diagnostic/profile/、probe.json | 设备事件、可选 msprof 报告与分类摘要 |
| error.log 或各阶段 runner.log | 编译、运行或契约异常 |

排错时先区分 CANN 未加载、驱动映射不符、编译失败、运行时错误和校验失败。多卡环境由容器及 ACL 决定可见序号，勿照抄宿主机 NPU ID。若编译器不支持 .asc 直接调用方式，应接入当前 SDK 的工程构建命令。不要静默降级到 CPU。
