@echo off
rem Installs or updates Watch Party Audio. Double-click me.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
