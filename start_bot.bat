@echo off
REM Starts the bot in the mode set in config.json (dry_run by default). Extra options are passed on.
cd /d %~dp0
if not exist ".venv\Scripts\activate.bat" (
    echo Ambiente virtual .venv nao encontrado. Veja o README.
    pause
    exit /b 2
)
call ".venv\Scripts\activate.bat"
echo A arrancar no modo definido em config.json (dry_run por omissao: nenhuma ordem e enviada).
python mt5_bot.py %*
set "BOT_EXIT=%errorlevel%"
if not "%BOT_EXIT%"=="0" (
    echo.
    echo O bot terminou com o codigo %BOT_EXIT%. Veja bot.log.
    pause
)
exit /b %BOT_EXIT%
