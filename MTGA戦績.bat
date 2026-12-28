@echo off
cd /d "%~dp0"
start "" "%~dp0loading.html"
start "" pyw -3 "%~dp0app.pyw" --no-browser
