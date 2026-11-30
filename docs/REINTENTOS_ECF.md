# Reintentos automáticos en Ubuntu

Desde el directorio del backend, con su virtualenv activo y la misma configuración
de producción que Gunicorn:

```bash
python manage.py migrate
python scripts/install_ecf_retry_cron.py --company 1
```

Reiniciar Gunicorn después del despliegue. El instalador conserva las otras tareas
de crontab y reemplaza únicamente su propia entrada si se ejecuta nuevamente.
El servidor debe tener cron activo y flock disponible. Ejecutar con el mismo usuario
del backend, con acceso a su certificado, base de datos y registros privados de envío.

La tarea corre cada minuto y procesa hasta 10 comprobantes secuencialmente, sin
superponerse con otra ejecución de esta tarea. No requiere el navegador abierto.
Incluye pendientes existentes E31/E32 de la empresa indicada en producción.
No libera procesos de caja que continúen marcados como activos.

El intento inmediato existente cuenta dentro del máximo de cinco reintentos.
Entre intentos se esperan 2, 5, 10, 20 y 30 minutos según el contador persistido
(el intento inmediato no espera). Los errores no reinician el contador.
Aceptados y rechazados quedan excluidos. Al agotar el límite sigue disponible
el flujo manual en Registros e-CF y flujo.

Se conserva el XML firmado y e-NCF. Si existe un envío RFCE previo se consulta
primero: solo una respuesta explícita código 0 permite autorizar el reenvío
idéntico, mediante el registro de transporte existente. HTTP 204, fallos de red
y resultados en proceso no autorizan reenvíos. E31 con Track ID se consulta;
un envío E31 incierto sin Track ID necesita conciliación manual.

Diagnóstico:

```bash
crontab -l
tail -n 50 /tmp/ecf-retry-1.log
```

La tarea depende de las respuestas de DGII; no garantiza aceptación durante una
indisponibilidad ni corrige errores fiscales de los datos.
