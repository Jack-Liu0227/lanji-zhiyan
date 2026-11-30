# -*- mode: python ; coding: utf-8 -*-
# 打包：build-app.bat（或 python -m PyInstaller "tools\览籍智研.spec" --noconfirm --clean）
# 关键三条（少一条打出来的包就是坏的）：
#   1) datas 必须带界面目录（apps/desktop/web）、Provider 目录（packages/contracts）和窗口图标，缺一个就坏
#   2) contents_directory='.'：界面目录与 exe 同目录 —— 服务与工作流都按「自己所在目录往上找」定位资源
#   3) pathex 必须带 packages/ 各包：入口在 apps/desktop/，静态分析要从那儿顺着 import 找过去
#   3) upx=False：UPX 压缩是杀软误报的主要来源

import os
import runpy
from pathlib import Path

_ROOT = os.path.dirname(os.path.abspath(SPECPATH))          # SPECPATH = tools/，仓库根在上一层
_PKGS = [os.path.join(_ROOT, 'packages', n) for n in
         ('database', 'workspace-core', 'workspace-service', 'connectors', 'ai-runtime')]

a = Analysis(
    [os.path.join(_ROOT, 'apps', 'desktop', 'server.py')],
    pathex=_PKGS,
    binaries=[],
    datas=[
        (os.path.join(_ROOT, 'apps', 'desktop', 'web'), 'web'),
        (os.path.join(_ROOT, 'VERSION'), '.'),
        (os.path.join(_ROOT, '.agents', 'skills', 'research-steward'), '.agents/skills/research-steward'),
        (os.path.join(_ROOT, '.agents', 'skills', 'workflow-orchestration'), '.agents/skills/workflow-orchestration'),
        (os.path.join(_ROOT, '.agents', 'skills', 'scheduled-research'), '.agents/skills/scheduled-research'),
        (os.path.join(_ROOT, 'tools', 'home'), 'tools/home'),
        (os.path.join(_ROOT, 'tools', 'build', 'icon.ico'), 'build'),
        (os.path.join(_ROOT, 'packages', 'contracts', 'providers_catalog.json'), 'packages/contracts'),
        # 迁移脚本：run_migrations() 读 exe 目录下的 migrations/，缺了就静默不升级 schema
        # （task_links 等表建不出来 → /api/state 500、界面白屏；1.1 就这么坏过）
        (os.path.join(_ROOT, 'migrations'), 'migrations'),
        (os.path.join(_ROOT, 'archive', 'migrations'), 'archive/migrations'),
    ],
    hiddenimports=['pdfplumber', 'pypdf', 'cryptography', 'PIL', 'pypdfium2', 'webview',
                   'research_core', 'workflow', 'team', 'schedule', 'papertran', 'zotero', 'vault',
                   'mail', 'rss', 'integrations', 'guards', 'pdfio', 'agent_settings', 'agent_protocols',
                   'capabilities', 'skill_registry', 'workflow_layout', 'folder_picker', 'agent_integrations',
                   'feishu', 'zotero_sync', 'zotero_staged', 'workflow_node_workbench', 'task_output_versions', 'node_output_editors', 'team_orchestration', 'workflow_export_revision', 'app_update', 'service_settings', 'feature_routes', 'tkinter', 'tkinter.filedialog',
                   'langgraph.graph', 'langgraph.channels', 'langgraph.pregel', 'langgraph.checkpoint.sqlite', 'task_adapters'],
    # 说明：pdfminer.six / pdfplumber 里有条件导入（cryptography 处理加密 PDF、PIL/pypdfium2 渲染），
    # 静态分析看不到，必须显式列出；PyMuPDF(AGPL) 已弃用，见 pdfio.py。
   # cryptography: pdfminer.six 里是条件导入，静态分析看不到   # PyMuPDF(AGPL) 已弃用，见 pdfio.py / requirements.txt
    hookspath=[os.path.join(_ROOT, 'tools', 'hooks')],       # hooks/hook-workflow.py 用来顶掉同名 contrib 钩子（见该文件注释）
    hooksconfig={},
    runtime_hooks=[],
    # 应用一行都没用到下面这些；它们是被 3.10 里别的包连带拖进来的（torch 还是 CUDA 版）。
    # 不排除的话包 3.1GB —— 没法发给别人下载。将来真要加 OCR/机器学习功能，把对应项去掉即可。
    excludes=[
        'torch', 'torchvision', 'torchaudio',
        'onnxruntime', 'rapidocr_onnxruntime', 'cv2', 'shapely', 'pyclipper',
        'numba', 'llvmlite', 'h5py', 'pandas', 'matplotlib', 'scipy', 'sklearn',
        'google', 'pyreadline3', 'win32com',
        # 注意：cryptography（pdfminer.six 加密 PDF）和 yaml（server.py 读配置）不能排，
        # excludes 优先级高于 hiddenimports，排了就是 Startup 崩溃（已踩）。
    ],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='览籍智研',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=os.path.join(_ROOT, 'tools', 'build', 'icon.ico'),
    contents_directory='.',
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='览籍智研',
)

runpy.run_path(os.path.join(_ROOT, 'tools', 'installer.py'))['write_manifest'](Path(coll.name))
