@echo off
rem PyQt-интерфейс (ФТ-5.3): живая хронология ReAct + панель здоровья.
rem Важно: запускается ТОЛЬКО питоном из .venv (в нём стоит PyQt6),
rem а не системным python.
cd /d %~dp0
.venv\Scripts\python.exe -m src.main ui
if errorlevel 1 (
    echo.
    echo =========== ЗАПУСК НЕ УДАЛСЯ — текст ошибки выше ===========
    pause
)
