# Reutilización de e-NCF rechazados

Fuente: Descripción Técnica Servicios DGII, Consulta de resultado e-CF y
Recepción RFCE, parámetro `secuenciaUtilizada`:
https://dgii.gov.do/cicloContribuyente/facturacion/comprobantesFiscalesElectronicosE-CF/Documentacin%20sobre%20eCF/Informe%20y%20Descripci%C3%B3n%20T%C3%A9cnica/Descripcion%20Tecnica%20Servicios%20DGII.pdf

- `false`: DGII permite reutilizar la secuencia tras corregir la causa.
- `true`: la secuencia no puede reutilizarse.
- Ausente o con tipo inválido: permiso desconocido; nunca equivale a false.

En Registros e-CF y flujo, un rechazado actual permite Verificar reutilización.
La consulta no reserva ni envía comprobantes. El botón posterior indica
Reintentar mismo e-NCF o Reemitir con nuevo e-NCF según la respuesta.
Toda operación vuelve a consultar DGII antes de archivar o modificar el intento.
Las respuestas sin confirmación, HTTP 204 y errores de red no autorizan reutilizar.

El reintento con el mismo número conserva el rango y contador, archiva el XML y
Track ID anteriores, regenera desde la venta guardada, vuelve a firmar y envía.
El registro de transporte exige un rechazo con sequence_used=false, archiva el
intento anterior atómicamente y bloquea un segundo envío simultáneo.
Si falla antes del envío, el mismo intento preparado puede continuarse con las
acciones normales; no es necesario asignar otra secuencia.

Los intentos ya sustituidos son históricos de solo lectura. No se reactivan
números anteriores de una venta que ya fue reemitida.

Desplegar backend, ejecutar `python manage.py migrate` (0015), reiniciar Gunicorn
y desplegar frontend. Los registros antiguos empiezan con permiso desconocido;
requieren consultar DGII. No se rellenan permisos a partir de códigos de error.
