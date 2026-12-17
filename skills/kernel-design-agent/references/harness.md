# 可复用实验接口

已有完整工具时直接接入其命令。下面的 [experiment.py](../scripts/experiment.py) 是可选的 Python 3.9+ 标准库驱动，适合固定工作量、每窗提交并收齐全部结果的计时。自定义能耗、动态到达或限时提前终止任务可复用这里的记录与验证约定，按项目实现统计。不要篡改真实工作量去适配示例。

## 在空白目录冒烟验证

把 K 设为 Skill 所在目录的绝对路径。默认安装位置可用 `K="${CODEX_HOME:-$HOME/.codex}/skills/kernel-design-agent"`。以下命令在当前项目的 `experiments` 下生成独立记录。为每次运行分配新名字。示例只校验 CPU 整数平方和，没有设置性能门槛。

```bash
python3 "$K/scripts/experiment.py" run "$K/assets/demo.json" "$K/assets/demo_adapter.py" ref --variant base
python3 "$K/scripts/experiment.py" run "$K/assets/demo.json" "$K/assets/demo_adapter.py" opt --variant candidate --parent ref
python3 "$K/scripts/experiment.py" compare experiments/ref experiments/opt
python3 "$K/scripts/experiment.py" replay experiments/opt
python3 "$K/scripts/experiment.py" probe "$K/assets/demo.json" "$K/assets/demo_adapter.py" diag --variant base
```

负向测试单独执行，下列命令预期返回 1，报告 regular 和 tail 失败，不进入计时。

```bash
python3 "$K/scripts/experiment.py" run "$K/assets/demo.json" "$K/assets/demo_adapter.py" bad --variant broken
```

## 接入项目

将 [示例适配器](../assets/demo_adapter.py) 与 [配置](../assets/demo.json) 复制到项目，替换四个函数。适配器是受信任的本地 Python 代码，加载时即会执行。只运行已检查且获准的代码。避免在导入时启动设备工作或修改外部状态。函数接收绝对路径 folder、契约字典的副本、显式 variant 字符串。使用同一份适配器支持对照和候选。

| 函数 | 实现约定 |
|---|---|
| build | 仅做主机侧独立构建，返回非空产物的绝对路径。若主机库和 kernel 分离，返回含各文件摘要的清单，后续钩子加载前复核每个文件。存构建命令、真实设备、工具链、源码差异和权重摘要到运行目录 |
| validate | 加载刚构建的产物，验证实际设备与契约，保存各输出和状态的原始指标、阈值、失败样本。返回与 checks 完全同名的字典，值为 Python 布尔值。缺项、额外项、非布尔值均报错。脚本不会自动推导精度 |
| benchmark | 用同一产物、同一权重、约定的初态和负载，显式完成热身与异步等待。返回逐窗事件列表，建议计时全部结束后再批量返回，避免记录过程干扰。保存批次、资源、重启和计划信息供审计 |
| probe | 可选。调用项目 profiler、插桩或消融构建，返回可序列化对象。仅 probe 命令调用，单独记录，跳过精度和验收，禁止作为正式结果 |

契约字段 device 指物理设备唯一标识，environment 记录主机和软件栈，workload 标明工作与输入指纹，reference 含参考模型、权重和阈值指纹，boundary 指计时范围。checks 是非空检查名列表。requests 与 windows 为正整数。可增加项目自定义字段，代码版本和可变调度放在 variant 和单次运行记录中。比较时两份契约必须一致。以不同批次、相同总量比较调度时，记录各自真实切分。

### 一窗内分三次返回

若 requests 为 6，一窗可表示为 `[[0.8, 2], [1.4, 3], [2.1, 1]]`。每项是相对同一起点的累计毫秒和**这一次新增**的有效请求数。按完成时间非降序排列。适配器负责确认请求唯一、输出完整、状态可用及真实设备。驱动只能验证总数和事件格式。单算子可设 requests 为 1，每窗返回 `[[elapsed_ms, 1]]`。重启实验建议每个进程独立保存一组记录。

可选 deadline_ms 与 max_misses 须一起设置。若时限为 2 ms，例中按时 5 路，整窗超时，总时间 2.1 ms。没有时限时仅给出 measured，不推断是否验收。分位数为最近秩，所有尾部样本计入。compare 给出对照减候选的差值，同时报告两侧的超时和最差窗，不自动晋级。

### 隔离与证据

`--root` 指向所有候选共享的实验根目录。每次 run 只创建新目录。构建可并行。验证、计时和诊断共用按 device 标识的互斥文件，冲突立即退出，换新运行名重新排队。它只协调同一路径、同一标识、支持排他创建的文件系统上的本驱动进程。其他用户、编译负载、其他根目录或别名不会自动隔离。异常中断留下的锁须查明对应任务已经结束，再由资源所有者处理。正式测量还应避开主机争用。

目录中保存契约、版本关系、适配器与构建摘要、验证记录、原始窗口、摘要和证据清单。replay 从保存的原始数据复算，不重新上板。compare 拒绝契约或适配器不一致的数据。摘要能发现意外修改，无法证明适配器诚实或设备空闲。验证失败或超出允许的失败窗数返回 1，异常返回非零。以 summary.json、error.log 和进程退出码一起判断。工具不负责远程部署、设备分配或替用户选择精度标准。
