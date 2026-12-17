@echo off
chcp 65001 >nul
setlocal
set "HERE=%~dp0"
set "STATE=%LOCALAPPDATA%\INARI-RU"
set "VPY=%STATE%\venv\Scripts\python.exe"
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (where python >nul 2>nul && set "PY=python")
if not defined PY (
  echo Не найден Python 3.10 или новее. Установите его с https://www.python.org/downloads/ ^(галочка Add python.exe to PATH^)
  if "%~1"=="" pause
  exit /b 1
)
if not exist "%VPY%" (
  %PY% -m venv "%STATE%\venv"
  if errorlevel 1 (
    echo Не удалось создать venv в %STATE%\venv
    if "%~1"=="" pause
    exit /b 1
  )
)
"%VPY%" -c "import UnityPy, PIL; from importlib.metadata import version; assert version('UnityPy') == '1.25.4'; assert hasattr(PIL.Image, 'Resampling')" >nul 2>nul
if errorlevel 1 (
  echo Установка зависимостей ^(UnityPy 1.25.4, Pillow^)...
  "%VPY%" -m pip install --quiet --disable-pip-version-check "UnityPy==1.25.4" "Pillow>=10.0"
  if errorlevel 1 (
    echo Не удалось установить зависимости. Проверьте интернет
    if "%~1"=="" pause
    exit /b 1
  )
)
if exist "%HERE%resources\manifest.json" (
  "%VPY%" "%HERE%inari_ru_install.py" --resources "%HERE%resources" %*
) else (
  "%VPY%" "%HERE%inari_ru_install.py" %*
)
set "RC=%ERRORLEVEL%"
if "%~1"=="" pause
exit /b %RC%
