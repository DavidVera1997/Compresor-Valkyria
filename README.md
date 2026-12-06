# Compresor Valkyria

Bot de Telegram que comprime vídeos manteniendo la calidad, con cola de trabajos,
selección de pista de audio y subtítulos, y entrega del resultado **como vídeo MP4
reproducible** (no como documento).

- Bot: [@CompresorValkyriabot](https://t.me/CompresorValkyriabot)
- Motor: FFMPEG (`libx264`, AAC, `mov_text`) sobre Docker.
- Interfaz, mensajes y errores: en español.

## Arranque

```bash
cp .env.example .env
# Edita BOT_TOKEN, OWNER y las credenciales API_ID/API_HASH de my.telegram.org

# Solo la primera vez: saca el bot de la Bot API en la nube para que el
# servidor local pueda recibir sus updates (el token no cambia).
set -a; . ./.env; set +a
curl -s "https://api.telegram.org/bot${BOT_TOKEN}/logOut"

docker compose up -d --build
docker compose ps
docker compose logs -f --tail=100
```

El bot se reinicia solo (`restart: unless-stopped`) y tiene healthcheck contra
`/data/heartbeat`. Arranca dos contenedores: `telegram-bot-api` (servidor local
de la Bot API, sin puerto público) y `bot` (aiogram + FFMPEG).

## Servidor local de la Bot API

El contenedor `telegram-bot-api` corre en modo `--local` y comparte el volumen
`tg-api-data` con el bot, que lo monta en `/var/lib/telegram-bot-api` de solo
lectura. Así funciona:

- `getFile` devuelve la **ruta absoluta** del archivo; el bot la usa directamente
(no duplica el vídeo) y FFMPEG lee de ahí.
- La Bot API no informa del progreso de `getFile`, pero el servidor escribe el
archivo en el volumen poco a poco: el bot vigila su tamaño y muestra **barra de
progreso real** con porcentaje, MB y tiempo restante.
- **Descarga sin límite de tamaño**: un vídeo de 2,3 GB ya se puede procesar.
- **Subida de hasta 2000 MB**: el resultado comprimido debe caber en ese tope.
  Si el original supera ese peso, el resultado también puede superarlo.
- El servidor guarda una copia de cada archivo en el volumen. Se puede limpiar
  de vez en cuando (los trabajos en curso no se tocan):

  ```bash
  docker compose exec telegram-bot-api find /var/lib/telegram-bot-api -type f -mmin +180 -delete
  ```

- **Permisos:** el servidor crea los archivos con permisos `0600` del usuario
  `telegram-bot-api` (uid/gid **101**). Por eso el servicio `bot` lleva
  `user: "101:101"`, el mismo uid, y el volumen `bot-data` debe pertenecer a 101.
  Si actualizas la imagen del servidor y cambia ese uid, ajusta ambos valores:
  `docker run --rm --user 0 -v compresor-valkyria_bot-data:/data --entrypoint sh compresor-valkyria-bot:latest -c 'chown -R <uid>:<gid> /data'`.
- Si el bot avisa de que no encuentra el archivo, revisa que ambos contenedores
  monten el mismo volumen y que el uid coincida.

## Comandos

| Comando | Descripción |
|---|---|
| `/start` | Presentación y límites actuales |
| `/help` | Ayuda completa |
| `/ping` | Latencia |
| `/status` | Cola, trabajo actual, memoria y disco libres |
| `/id` | Tu ID de Telegram (para `OWNER`) |
| `/plans` | Ver y comprar planes (botón «💎 COMPRAR PLAN») |
| `/myplan` | Tu plan, vencimiento y compresiones disponibles |
| `/payments` | Compras pendientes de revisión (propietario) |
| `/tasa` | Ver o fijar la tasa USD→CUP a mano (propietario) |
| `/clear` | Vacía la cola (propietario) |
| `/logs` | Últimas 120 líneas del registro (propietario) |
| `/getcode` | Ajustes de FFMPEG actuales (propietario) |
| `/setcode …` | Sustituye los ajustes de FFMPEG (propietario) |
| `/setcode reset` | Vuelve a los ajustes automáticos (propietario) |

## Calidad, velocidad y formatos

Valores por defecto (configurables en `.env`):

- **Vídeo:** H.264 (`libx264`), `CRF 24`, preset `veryfast`, `yuv420p`, `+faststart`.
- **Calidad:** siempre automática con CRF; no se elige tamaño ni se usan 2 pasadas.
- **Resolución:** se reduce solo si supera el máximo configurado; nunca se amplía.
- **Audio:** si la pista elegida ya es AAC se **copia sin recodificar** (calidad intacta
  y más rápido). Si no, se convierte a AAC 160k (320k en 5.1), sin gastar más bits
  de los que tenía el original. Con tamaño objetivo, el audio se ajusta al
  presupuesto del archivo (64–128k).
- **Subtítulos:** los de texto (SRT, ASS/SSA, WebVTT, mov_text…) se convierten a
  `mov_text` y se incrustan en el MP4. Los de imagen (PGS/DVD/DVB) no son
  compatibles con MP4: se avisa y se omiten.
- **Contenedor de salida:** siempre `.mp4`, con el átomo `moov` al principio para
  que Telegram pueda reproducirlo y hacer streaming sin descargarlo entero.

La velocidad se mantiene con `preset veryfast`, threads limitados y copia del audio
AAC. Si quieres más ahorro (más lento), sube `CRF` a 26–28. Si quieres más calidad,
baja a 22–23. El preset `faster`/`fast` reduce tamaño algo más a costa de tiempo.

La calidad es siempre automática: CRF elige el bitrate según el contenido, sin
dos pasadas y sin pedir un tamaño objetivo.

## Selección de audio y subtítulos

Tras descargar el vídeo, si hay más de una pista de audio o subtítulos de texto, el
bot muestra un panel en dos pasos:

1. `🎧 N · idioma` para elegir la pista de audio (solo el idioma; si la pista
   no trae idioma, solo el número).
2. `💬 N · idioma` para elegir el subtítulo, o `🚫 Sin subtítulos`. Ahí también
   están `⬅️ Audio` para volver, `✅ Comprimir` para empezar y `❌ Cancelar`.

La calidad es siempre automática (CRF); no hay paso de tamaño.

Si no respondes en 10 minutos, se usa el audio predeterminado y se dejan los
subtítulos desactivados. El audio AAC elegido se copia tal cual; solo se
recodifica cuando el códec no es AAC.

Mientras trabaja, el mensaje de estado lleva un botón `✖️ Cancelar` (doble
confirmación) que corta la descarga, la compresión o la subida en curso. Al
pulsar `✅ Comprimir` se **abre un mensaje nuevo** encabezado por
`✅ Pistas seleccionadas` con el `🎧 Audio` y el `💬 Subtítulos` elegidos, y
ahí va todo el progreso; el mensaje de estado anterior y el panel se borran.
Al terminar, **ese mensaje nuevo se convierte en el vídeo** (sin mensajes
extra) y el pie lleva el **nombre del vídeo como título** (en negrita, fuera
de la cita) y debajo una **cita** con el resumen: `🎬 Antes`, `📦 Después` (con
el porcentaje), `🎧 Audio`, `💬 Subtítulos` y `⏱ Compresión en`.

## Compra de planes

Mismo catálogo, precios, métodos y **cuenta de pago** que Ladrón de Contenido:
Premium ($1/mes, 100 compresiones) y VIP ($2/mes, 1.500 compresiones). El
plan gratis da **1 vídeo por semana** de hasta **2 GB**; los de pago no tienen
ese tope de 2 GB (el techo real es lo que admita la Bot API). El
botón `💎 COMPRAR PLAN` está en `/start`; `/plans` abre el mismo panel.

- **Flujo**: plan → método de pago → datos de la cuenta → `✅ Ya realicé el pago`
  → el usuario manda la captura (foto o documento) → el propietario la aprueba o
  rechaza con los botones del aviso.
- **Telegram Stars**: se emite una factura XTR del propio bot; el plan se activa
  solo cuando Telegram confirma el cobro (no lleva comprobante).
- **Tasa USD→CUP**: se lee del canal `EXCHANGE_RATE_CHANNEL`
  (`t.me/s/<canal>`) una vez al día a las **8:00 de Cuba**
  (`EXCHANGE_RATE_HOUR`, `EXCHANGE_RATE_TIMEZONE`); si el bot es admin del
  canal, también del post nuevo al momento.
  Sin tasa no se inventa ninguna cantidad: se muestra el importe en USD.
- **Planes y límites**: `PURCHASES_ENABLED`, `*_PRICE_CENTS`, `PLAN_TERMS`,
  `FREE_WEEKLY_COMPRESSIONS`, `FREE_PERIOD_DAYS`, `FREE_MAX_INPUT_MB` y
  `*_MONTHLY_COMPRESSIONS` en `.env`. La cuota se reserva al encolar y se
  devuelve si el trabajo falla o se cancela.
- **Cuentas de pago**: en `app/monetization.py` (`PAYMENT_DETAILS`), las mismas
  direcciones, correos y teléfono que el otro bot.

## Límites y protección contra OOM

El bot está pensado para un servidor pequeño y compartido:

- **Un solo trabajo a la vez** (cola de 8). El resto espera.
- Contenedor limitado a **1 GB de RAM** y **1,5 CPU** (`mem_limit`, `memswap_limit=1g`
  para no tirar de swap, `cpus`, `pids_limit=256`).
- FFMPEG corre con `nice 10` y `oom_score_adj=600`: si el contenedor se queda sin
  memoria, el sistema mata a FFMPEG antes que al bot.
- `-threads 2` y `-filter_threads 1` para acotar el consumo de CPU/RAM.
- Resolución máxima 1080p, que reduce mucho la memoria frente a 4K.
- Antes de descargar se comprueba memoria libre y se exige disco para ~1,6 veces
  el tamaño del archivo + 512 MB (copia del servidor + salida; el original no se
  duplica). Si no hay recursos, espera hasta 3 minutos.
- Los archivos de trabajo se borran siempre al terminar (incluso si hay error), y
  al arrancar se limpian restos de ejecuciones anteriores. La copia del servidor
  local de la Bot API se conserva en `tg-api-data` (ver limpieza arriba).
- Límite de entrada: **4096 MB** (`MAX_INPUT_MB`), el máximo que puede enviar un
  usuario con Telegram Premium. El servidor local permite descargar cualquier
  tamaño; el tope real lo pone el disco del servidor. El plan gratis se queda en
  `FREE_MAX_INPUT_MB` (2000 MB); el propietario usa siempre `MAX_INPUT_MB`.
- Límite de subida: **2000 MB** por archivo (límite de la Bot API, también en
  local). Si el resultado lo supera, el bot lo avisa en el pie del vídeo.

## Rotación de logs

Dos capas independientes:

1. **Aplicación:** `RotatingFileHandler` en `/data/logs/bot.log`, 5 MB × 3 backups
   (`LOG_MAX_MB`, `LOG_BACKUPS`). El log de FFMPEG no se guarda completo: solo se
   retienen las últimas líneas en memoria para el mensaje de error.
2. **Docker:** driver `json-file` con `max-size: 10m` y `max-file: 3`.

El comando `/logs` envía solo las últimas 120 líneas, no el archivo entero.

## Telegram Serverless: por qué no puede ejecutar este bot

Telegram Serverless (`tgcloud`) **no es un VPS**: ejecuta módulos JavaScript en
isolates V8, sin paquetes npm, **sin sistema de ficheros y sin procesos hijos**.
Además:

- Descarga de archivos vía Bot API: **20 MB** máximo (`getFile`).
- Subida de archivos: **50 MB** máximo.
- Respuesta de `fetch`: **30 MB** máximo.
- Límites medidos por terceros (no publicados oficialmente): ~128 MB de heap JS,
  ~3 s de CPU por invocación, ~500 MB de SQLite. Sin cron ni tareas programadas.
- No hay precio/SLA públicos en la documentación.

Por tanto no puede ejecutar FFMPEG ni procesar un vídeo de tamaño normal: un
encode de 1080p tarda minutos, no 3 segundos. Aunque se usara un encoder externo,
el límite de 20 MB de descarga impide recibir el vídeo original y seguiría haciendo
falta un servidor/worker con FFMPEG.

Alternativas reales:

1. **Este contenedor Docker** en el VPS actual (funcionando).
2. La misma imagen en un proveedor de **contenedores serverless** con FFMPEG
   (Google Cloud Run, Fly.io, Koyeb, Railway…), que sí permite procesos y disco.
3. Híbrido: bot ligero en Serverless + API de transcodificación externa, sabiendo
   que el worker externo sigue siendo necesario para archivos >20 MB.

## Seguridad

- `.env` está en `.gitignore` y en `.dockerignore`; no se hornea en la imagen.
- El contenedor corre como usuario sin privilegios (`uid 101`, el mismo del
  servidor local para poder leer sus archivos), con raíz de solo lectura,
  `/tmp` en tmpfs y `no-new-privileges`.
- El servidor local de la Bot API no publica puertos: solo es accesible desde la
  red interna de Docker. `API_ID`/`API_HASH` solo viven en `.env` y en su contenedor.
- **Nunca publiques el token del bot ni el token CLI de Serverless.** Si se filtran,
  revócalos en [@BotFather](https://t.me/BotFather).
- El bot solo atiende a los IDs de `OWNER`. Si `OWNER` está vacío, queda abierto a
  cualquiera; no lo dejes así en producción.

## Estructura

```
app/
├─ __main__.py        # python -m app
├─ config.py          # variables de entorno y validación
├─ logs.py            # logging rotado
├─ compressor.py      # ffprobe, selección de pistas y FFMPEG
└─ main.py            # aiogram, cola, comandos, subida como vídeo
Dockerfile
docker-compose.yml
.env.example
```

## Comprobaciones realizadas

- `docker compose build` correcto con aiogram 3.31.0 sobre Python 3.11.
- Importación de `app.main` dentro de la imagen: sesión marcada como local y
  `MAX_INPUT_MB=4096`.
- Prueba real contra Telegram con el contenedor desplegado: subida de un archivo,
  `getFile` devolviendo ruta local del volumen, lectura correcta desde el bot
  (uid 101) y borrado del mensaje de prueba.
- Progreso de descarga real con un archivo de 40 MB: 0 % → 7 % → 25 % → 44 % →
  63 % → 82 % → 99 % → 100 % en 3,5 s, con MB descargados y ETA.
- Despliegue verificado: ambos contenedores arriba, bot `healthy` y
  `getMe` correcto a través del servidor local.
- Prueba con un MKV 1080p de 2 pistas de audio y 1 subtítulo SRT:
  - audio elegido (inglés) conservado como AAC sin recodificar,
  - subtítulo convertido a `mov_text` e incrustado,
  - salida 1280×720 MP4, 24 MB → 1,4 MB en 4,4 s con `veryfast`,
  - `ffprobe` confirma una sola pista de audio y el subtítulo.
- Contenedor `healthy`, 46 MB de RAM en reposo, sin webhook activo.
- Modo tamaño objetivo con FFMPEG 7: vídeo sintético de 8 s 720p (8,4 MB),
  objetivo 1 MB → salida 0,98 MB en 2 pasadas, una sola pista de audio AAC y
  sin restos de los archivos de la primera pasada.
- Migración a aiogram 3: importación del bot con `BOT_API_URL` local, sesión
  marcada como `is_local=True` y lectura con progreso del archivo compartido.
  No se pudo probar contra Telegram real desde este entorno.
