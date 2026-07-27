# 🗂️ Comic Vault

Gestor de colección de cómics con interfaz gráfica moderna.

## ¿Qué podés hacer?
- Agregar cómics con portada, precio, rating, estado (leído/sin leer)
- Filtrar y buscar tu colección
- Ver estadísticas: total gastado, gasto mensual, top series, mejor puntuados

---

## Opción A: Generar el .exe (Windows)

> Necesitás tener Python 3.8+ instalado.

1. Abrí la carpeta del proyecto en el Explorador de Windows
2. Doble clic en **`build_exe.bat`**
3. Esperá 1-2 minutos
4. El archivo `ComicVault.exe` estará en la carpeta `dist\`
5. Copiá `ComicVault.exe` donde quieras y ejecutalo

> ⚠️ La base de datos `comics.db` se crea automáticamente en la misma
> carpeta que el .exe. No la borres — ahí están todos tus datos.

---

## Opción B: Ejecutar directamente con Python

```
pip install flask pillow
python app.py
```

El navegador se abre solo en http://127.0.0.1:5000

---

## Estructura del proyecto

```
comic_manager/
├── app.py              ← Aplicación principal
├── requirements.txt    ← Dependencias
├── launcher.bat        ← Ejecutar con Python (Windows)
├── build_exe.bat       ← Generar el .exe
├── templates/          ← Pantallas HTML
│   ├── base.html
│   ├── index.html      ← Colección principal
│   ├── add_edit.html   ← Agregar / editar
│   └── stats.html      ← Estadísticas
└── static/
    └── style.css       ← Estilos
```
