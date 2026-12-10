# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec — stock-api 单文件 sidecar (Web 后端, 无 PyQt5).

构建命令（在仓库根目录执行；root 为硬编码本机路径，见下方注释）::

    cd "D:\\小光工作区\\projects\\stock-classroom"
    C:\\Python314\\python.exe -m PyInstaller package/stock_api.spec --noconfirm --clean

默认产物: ``<cwd>/dist/stock-api.exe``（PyInstaller 的 distpath 默认取当前工作目录），
发布前复制到 ``package/dist/stock-api.exe``::

    Copy-Item dist\\stock-api.exe package\\dist\\stock-api.exe -Force

5.4.0 变更：P0–P4 新增的后端包（公司经营 backend/company、运行时
backend/agent_runtime、MCP backend/mcp_server、工作台 backend/workbench、
公司/运行时 API 蓝图）原先只靠 modulegraph 静态追踪，函数内延迟导入 +
动态 ``from backend.company import ...`` 在冻结环境里容易漏收，这里显式收集。
"""
from PyInstaller.utils.hooks import collect_submodules, collect_data_files

root = r"D:\小光工作区\projects\stock-classroom"


def _submodules(package):
    """收集包内全部子模块，但剔除 tests（体积/无运行时用途，且会拖入 pytest）。"""
    return [name for name in collect_submodules(package) if ".tests" not in name]


# akshare 自带 CSV/JSON 数据文件(file_fold 等), 必须打包为 data
datas = []
datas += collect_data_files('akshare')
datas += collect_data_files('pandas')
binaries = []
hiddenimports = [
    'backend.api.server', 'backend.api.settings_store', 'backend.api.paths',
    'backend.api.envelope', 'backend.api.jobman',
    'data_manager', 'indicators', 'akshare_source', 'data_lhb',
    'backend.paper_worker', 'backend.trainer_engine',
    'backend.strategy.metrics', 'backend.strategy.describe',
    'backend.strategy.portfolio_rebalance', 'backend.strategy.regime',
    'backend.strategy.sell_rules', 'backend.strategy.position_guard',
    'backend.trade_engine.engine', 'backend.trade_engine.schema',
    'backend.agent.llm_client', 'backend.agent.toolkit', 'backend.agent.research_loop',
    'backend.agent.gateway', 'backend.agent.jobs', 'backend.agent.services',
    'openai',
    # ── 5.4.0: P0–P4 后端（启动 + 公司/运行时/工作台/MCP 端点）──
    'backend.notify',            # /api/notify/list（backend.api.paths.DATA_DIR -> SC_DATA_DIR）
    'backend.metrics',           # /api/system/metrics
    'backend.company', 'backend.company.first_run', 'backend.company.scheduler',
    'backend.company.model_metrics_source', 'backend.company.model_monitor',
    'backend.company.bootstrap', 'backend.company.db', 'backend.company.alerts',
    'backend.agent_runtime', 'backend.agent_runtime.watchdog', 'backend.agent_runtime.cli',
    'backend.agent_runtime.manager', 'backend.agent_runtime.config',
    'backend.mcp_server', 'backend.mcp_server.__main__', 'backend.mcp_server.server',
    'backend.workbench', 'backend.workbench.runner', 'backend.workbench.protocol',
    'backend.api.blueprints.company', 'backend.api.blueprints.agent_runtime',
    'backend.api.blueprints.workbench',
]
hiddenimports += collect_submodules('akshare')
hiddenimports += collect_submodules('backend.factor_engine')
hiddenimports += _submodules('backend.company')
hiddenimports += _submodules('backend.agent_runtime')
hiddenimports += _submodules('backend.mcp_server')
hiddenimports += _submodules('backend.workbench')
hiddenimports += _submodules('backend.api.blueprints')

a = Analysis(
    [r'D:\小光工作区\projects\stock-classroom\package\run_web_api.py'],
    pathex=[root, r'D:\小光工作区\projects\stock-classroom\backend'],
    # 注意: 不要把 frontend 加入 pathex —— 该目录已于 2026-09-05 归档删除, backend 不再依赖 frontend.*
    # 筹码分布 JS 引擎已迁至 backend/cyq_calculator.js (随包分发)
    binaries=binaries,
    datas=datas + [(r'D:\小光工作区\projects\stock-classroom\backend\cyq_calculator.js', 'backend')],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['PyQt5', 'PySide6', 'matplotlib', 'PyQt6', 'scipy', 'torch',
              'torchvision', 'sklearn', 'tensorflow'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='stock-api',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=False,          # 无控制台窗口
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
