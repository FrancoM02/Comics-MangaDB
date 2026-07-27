@echo off
title Construyendo Comic Vault...
echo ============================================
echo   Construyendo Comic Vault.exe
echo ============================================
echo.

echo [1/3] Instalando dependencias...
pip install flask pillow pyinstaller

echo.
echo [2/3] Construyendo el .exe (puede tardar 1-2 minutos)...
pyinstaller ^
  --onefile ^
  --windowed ^
  --name "ComicVault" ^
  --add-data "templates;templates" ^
  --add-data "static;static" ^
  --hidden-import flask ^
  --hidden-import jinja2 ^
  --hidden-import werkzeug ^
  --hidden-import sqlite3 ^
  app.py

echo.
echo [3/3] Listo!
echo El archivo ComicVault.exe esta en la carpeta "dist\"
echo La base de datos comics.db se crea automaticamente
echo junto al .exe la primera vez que lo ejecutas.
echo.
pause
