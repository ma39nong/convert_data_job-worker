"""Install a distinct launcher; never replace ordinary or subtask launchers."""
from pathlib import Path
import shutil

root=Path(__file__).resolve().parents[1]
text=('[Desktop Entry]\nType=Application\nName=DAgger 数据转换\nComment=Franka-Sharpa 粗阶段、BC/RECAP 与 normal 自动上传\n'
      f'Exec="{root}/scripts/start_dagger_gui.sh"\nPath={root}\nTerminal=false\nIcon=folder-sync\nCategories=Development;Utility;\n')
app=Path.home()/'.local/share/applications/dagger-convert-ui.desktop';app.parent.mkdir(parents=True,exist_ok=True);app.write_text(text);app.chmod(0o755)
desktop=next((p for p in (Path.home()/'Desktop',Path.home()/'桌面') if p.is_dir()),None)
if desktop:
    target=desktop/'DAgger 数据转换.desktop';shutil.copy2(app,target);print(target)
print(app)
