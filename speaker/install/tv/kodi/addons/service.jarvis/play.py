"""Трек с сервера JARVIS в плейлисте Kodi: plugin://service.jarvis/?u=…&t=…&a=…

Kodi не читает теги у файлов по HTTP, поэтому сервер кладёт в плейлист такие ссылки:
при воспроизведении Kodi спрашивает этот скрипт, а он отдаёт адрес файла вместе с
названием, исполнителем, альбомом и обложкой — их видно на экране и на заставке.
"""
import sys
from urllib.parse import parse_qsl

import xbmcgui
import xbmcplugin


def main():
    """Отдаёт Kodi ссылку на трек с названием, исполнителем, альбомом и обложкой."""
    handle = int(sys.argv[1])
    q = dict(parse_qsl(sys.argv[2].lstrip("?")))
    url = q.get("u", "")
    if not url.startswith(("http://", "https://")):
        xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())
        return
    title = q.get("t") or ""
    li = xbmcgui.ListItem(label=title, path=url)
    tag = li.getMusicInfoTag()
    tag.setTitle(title)
    if q.get("a"):
        tag.setArtist(q["a"])
    if q.get("al"):
        tag.setAlbum(q["al"])
    if q.get("n", "").isdigit():
        tag.setTrack(int(q["n"]))
    if q.get("d", "").isdigit():
        tag.setDuration(int(q["d"]))
    if q.get("c"):
        li.setArt({"thumb": q["c"], "icon": q["c"]})
    xbmcplugin.setResolvedUrl(handle, True, li)


main()
