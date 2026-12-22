# url2speaker

**Play any internet radio on your Wi-Fi speaker by opening a URL.** From a phone's home screen, a Siri shortcut, a cron job or `curl`.

url2speaker is a small relay that runs on a machine on your network and turns plain HTTP requests into UPnP commands for the speaker. One Python file, standard library only.

<img src="docs/page.png" alt="Control page: favourites, volume, stop and station search" width="360">

*[Résumé en français](#en-français)*

## Quick start

You need Python 3.10+ and the speaker's IP address (ideally a fixed one, reserved in your router).

```sh
git clone https://github.com/jrmvii/url2speaker.git
cd url2speaker
ENCEINTE_IP=192.168.1.50 python3 url2speaker.py
```

Open `http://<this machine>:8790/`, search for a station, press ▶ to play it or ★ to keep it. To start with a few stations, copy `radios.example.txt` to `radios.txt`.

## Works with

| Speaker | Status |
|---|---|
| Audio Pro C10 MkII | Tested |
| Other UPnP/DLNA renderers | Untested. Ports and control paths [can be changed](#settings); reports are welcome |

Many LinkPlay tools rely on the speaker's HTTP API (`httpapi.asp`). On the C10 MkII tested here that API is closed, and [a Home Assistant user reported similar behaviour](https://github.com/home-assistant/core/issues/190108). url2speaker uses UPnP instead, which still answers on port 49152.

## URLs

Every command is a `GET`, so anything that can open a link can control the speaker.

| URL | Effect |
|---|---|
| `/` | Control page: favourites, volume, search, custom URL |
| `/play?url=<stream>&nom=<title>` | Play an http(s) stream. `.m3u` and `.pls` playlists are resolved; HLS (`.m3u8`) is refused |
| `/r/1`, `/r/2`… | Play the Nth favourite |
| `/stop` | Stop |
| `/vol/25`, `/vol/up`, `/vol/down` | Set or change the volume |
| `/status` | State, volume and current station, as JSON |
| `/search?q=…` | Search [radio-browser.info](https://www.radio-browser.info), a free station directory |
| `/radios` | Favourites, as JSON |
| `/fav?nom=…&url=…`, `/unfav/N`, `/up/N` | Add, remove or move up a favourite |

**Stream URLs** must be percent-encoded in `/play`. With `curl`:

```sh
curl -G http://192.168.1.10:8790/play --data-urlencode "url=https://example.com/stream?id=1&format=mp3" --data-urlencode "nom=My radio"
```

**iPhone and Siri:** in Shortcuts, add a *Get Contents of URL* action with `http://<this machine>:8790/r/1`, then name the shortcut after the station.

**Favourites** live in `radios.txt`, one `name<TAB>url` per line. The file is read on every request, so edits apply immediately.

## Settings

All settings are environment variables. (`enceinte` is French for *speaker*.)

| Variable | Default | Purpose |
|---|---|---|
| `ENCEINTE_IP` | *required* | Speaker's IP address |
| `ENCEINTE_PORT` | `8790` | Port the relay listens on |
| `ENCEINTE_ECOUTE` | `0.0.0.0` | Address the relay listens on |
| `ENCEINTE_CLIENTS` | private IPv4 ranges and `127.0.0.0/8` | Networks allowed to send commands, as comma-separated CIDRs |
| `ENCEINTE_HOTES` | *off* | Accepted `Host` headers, e.g. `192.168.1.10:8790,localhost:8790` (blocks DNS rebinding) |
| `ENCEINTE_PORTS_UPNP` | `49152,59152` | Speaker's UPnP ports, tried in order |
| `ENCEINTE_CHEMIN_AVTRANSPORT` | `/upnp/control/rendertransport1` | AVTransport control path |
| `ENCEINTE_CHEMIN_RENDERINGCONTROL` | `/upnp/control/rendercontrol1` | RenderingControl control path |

## Run it as a service

[`url2speaker.service`](url2speaker.service) is a sandboxed systemd unit. Set your addresses in it, then:

```sh
sudo install -D -m 644 url2speaker.py /opt/url2speaker/url2speaker.py
sudo install -m 644 url2speaker.service /etc/systemd/system/
sudo systemctl enable --now url2speaker
```

Favourites are then stored in `/var/lib/url2speaker/radios.txt`.

## Security

**Run it on a home network you trust, and never expose it to the internet.**

- There is no login: any device in `ENCEINTE_CLIENTS` can control the speaker.
- Commands are plain `GET`s, so a web page opened on your network could trigger one: play a stream, change the volume, edit favourites. `ENCEINTE_HOTES` does not prevent this.
- Set `ENCEINTE_HOTES`, which is off by default: it stops outside websites from reading the relay's responses through DNS rebinding.
- Behind a reverse proxy or a published Docker port, the relay may see the proxy's address instead of the client's. `ENCEINTE_CLIENTS` then no longer filters anything, so restrict access at the proxy.
- Requested URLs appear in the logs, and `/status` shows the one playing. Avoid stream URLs that contain a password or token.
- Playlists are the one thing the relay downloads from a URL you give it. Those downloads only go to public addresses, checked again at each redirect, with limits on size, time and nesting.

## Tests

```sh
python3 -I test_garde_fous.py -v   # playlist download safeguards
python3 -I test_relais.py -v       # the relay against a fake speaker
```

## En français

url2speaker lance n'importe quelle radio internet sur une enceinte Wi-Fi en ouvrant une simple URL : écran d'accueil du téléphone, raccourci Siri, `curl`. Il tourne sur une machine du réseau local et pilote l'enceinte en UPnP. Testé sur Audio Pro C10 MkII ; l'interface et le code sont en français.

Démarrage : `ENCEINTE_IP=192.168.1.50 python3 url2speaker.py`, puis ouvrir `http://<cette machine>:8790/`. À réserver à un réseau domestique de confiance : le relais n'a pas d'authentification.

## License

[MIT](LICENSE) © 2026 Jérémy Vtipil

Independent project, not affiliated with Audio Pro or LinkPlay. Product names belong to their owners.
