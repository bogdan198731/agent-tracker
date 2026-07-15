@echo off
rem Agent Tracker one-click launcher (double-click me).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0launch.ps1"
if errorlevel 1 pause
