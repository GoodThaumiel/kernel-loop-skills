# Kernel Design Agent

从一条可复现的基线开始，用硬件实测筛选候选，把通过的实现和失败的反例带入下一轮。通用流程独立于硬件，仓库同时提供可直接上板的 Ascend 310P 实验环境。

- [Skill 入口](skills/kernel-design-agent/SKILL.md)
- [310P 上板与示例工程](skills/kernel-design-agent/references/hardware/ascend310p/harness/guide.md)
- [310P 设计案例](skills/kernel-design-agent/references/hardware/ascend310p/index.md)
- [自定义后端与 CPU 冒烟测试](skills/kernel-design-agent/references/harness.md)

## 直接在 310P 机器运行

在可访问设备的 Linux 主机或容器里加载 CANN 开发环境，准备 Python 3.9+、NumPy、bisheng 和 g++。从仓库根目录执行下列命令，无需安装 Codex、PyTorch 或加载模型权重。

```bash
K="$PWD/skills/kernel-design-agent"
H="$K/references/hardware/ascend310p/harness"
python3 -B "$H/kda.py" doctor --device 0
python3 -B "$H/selftest.py" --device 0
```

自测会在当前目录下的 `experiments/` 创建隔离副本。负向样例会打印 `validation_failed`，最后的 `PASS` 表示两种分块、错误拦截、计时复算和设备探针均通过。另有可选的 `--msprof`。已在 310P3、CANN 9.2.1 上实测。

## 开发第一个算子

```bash
python3 -B "$H/kda.py" init my-kernel
python3 -B "$H/kda.py" run base --project my-kernel
python3 -B "$H/kda.py" run trial --project my-kernel --variant wide --parent base
python3 -B "$K/scripts/experiment.py" compare experiments/base experiments/trial
```

替换新工程里的 `kernel.asc`、`reference.py` 和 `config.json`，分别定义设备实现、数学参考和验收条件。示例为独立请求的有状态向量计算。正式路径用单流串行分批，计入输入上传、计算和输出回传。状态默认驻留在设备。默认未配置业务时限，`measured` 只表示完成测量。

## 作为 Codex Skill 使用

从仓库根目录将完整 Skill 复制到本机。已有同名目录时先比较改动，以下命令会跳过已有目录。

```bash
dest="${CODEX_HOME:-$HOME/.codex}/skills"
mkdir -p "$dest"
if [ ! -e "$dest/kernel-design-agent" ]; then
    cp -R skills/kernel-design-agent "$dest/"
fi
```

在新会话中可用下面的提示启动任务。

> 使用 $kernel-design-agent，先读取项目验收要求，复现基线，再根据实测瓶颈准备独立候选。每轮保留反例，合并后重跑整网验收。

案例仅保留技术方法和复验思路。实验目录可能包含输入、状态、权重、路径和工具链信息，请在本地保管。仅运行可信的适配器和设备代码。
