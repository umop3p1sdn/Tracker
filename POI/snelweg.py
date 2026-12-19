#!/usr/bin/env python3
"""Snelwegnet voor HO-ME Live Tracker (v67.4) - gemaakt door de POI-fabriek (fabriek.py), 1x per maand.

Sjoerd: "Gewoon de snelste weg via mijn kaarteninfo. Pak diverse wegen en neem de snelste." De app rekent bij het profiel
Snel eerst ZELF de snelste weg over dit netwerk (snelwegen + autowegen, met op- en afritten), zet daar om de 50 km gele
punten op, en laat BRouter daarna elk stuk rekenen. Zo liggen de gele punten meteen op de snelweg die je echt neemt.

Invoer: per land een klein extract met alleen highway=motorway,motorway_link,trunk,trunk_link (osmium tags-filter, met de
knopen die die wegen gebruiken). Een weg die in twee landen staat (grens) telt één keer (zelfde OSM-nummer).

Netwerk: KNOPEN = begin/eind van een weg en elke plek waar wegen elkaar raken (een OSM-knoop die in twee wegen zit - zo
hangen snelweg en afrit aan elkaar). WEGSTUKKEN = het stuk weg tussen twee knopen, met lengte (m), snelheid (km/u) en een
paar VORMPUNTEN: echte OSM-knopen van die weg, hooguit om de VORM_STAP_M (daar kan de app een geel punt neerzetten - op
de rijbaan zelf, niet ernaast). Eenrichting (snelweg, afrit, of oneway=yes/-1/rotonde) = één richting; anders beide.

Bestand (snelweg.bin, gzip; alles little-endian, elke reeks begint op een veelvoud van 4 bytes):
  kop      'HMSW', u16 versie (1), u16 0, u32 knopen, u32 wegstukken, u32 vormpunten
  knopen   i32 lat*1e6 [knopen], i32 lon*1e6 [knopen]
  stukken  u32 van [w], u32 naar [w], u32 lengte_m [w], u32 eerste_vormpunt [w], u16 aantal_vormpunten [w] (+ opvulling),
           u8 kmh [w] (+ opvulling), u8 vlag [w] (+ opvulling)   vlag: 1 = beide richtingen, 2 = op-/afrit, 4 = autoweg (trunk)
  vorm     i32 lat*1e6 [vormpunten], i32 lon*1e6 [vormpunten]   (van -> naar, zonder de twee knopen zelf)
Gegevens: (c) OpenStreetMap-bijdragers, ODbL 1.0.

Los testen:  python3 snelweg.py extract1.osm.pbf [extract2.osm.pbf ...] -o snelweg.bin.gz
"""
import argparse
import array
import gzip
import math
import re
import struct
import subprocess
import sys

FILTER = ['w/highway=motorway,motorway_link,trunk,trunk_link']
VORM_STAP_M = 2000            # hooguit om de 2 km een vormpunt (gele punten komen om de 50 km - dit is ruim genoeg)
STANDAARD_KMH = {'motorway': 120, 'trunk': 90, 'motorway_link': 60, 'trunk_link': 50}
MAX_KMH = 130                 # ook waar geen limiet geldt (Duitsland): reken met 130


def ont(s):
    """OPL-ontsnapping terugdraaien: %20% -> spatie."""
    return re.sub(r'%([0-9a-fA-F]+)%', lambda m: chr(int(m.group(1), 16)), s) if '%' in s else s


def tags_van(t):
    uit = {}
    if not t:
        return uit
    for paar in t.split(','):
        if '=' in paar:
            k, v = paar.split('=', 1)
            uit[ont(k)] = ont(v)
    return uit


def lees(pad, knopen, wegen):
    """Een extract lezen (osmium cat -> OPL-tekst). knopen: id -> (lat, lon); wegen: id -> (tags, [knoop-ids])."""
    p = subprocess.Popen(['osmium', 'cat', pad, '-f', 'opl'], stdout=subprocess.PIPE, text=True, bufsize=1 << 20)
    for regel in p.stdout:
        if not regel:
            continue
        soort = regel[0]
        if soort == 'n':
            delen = regel.split()
            nid = int(delen[0][1:])
            if nid in knopen:
                continue
            x = y = None
            for d in delen[1:]:
                if d[0] == 'x' and len(d) > 1:
                    x = float(d[1:])
                elif d[0] == 'y' and len(d) > 1:
                    y = float(d[1:])
            if x is not None and y is not None:
                knopen[nid] = (y, x)
        elif soort == 'w':
            delen = regel.split()
            wid = int(delen[0][1:])
            if wid in wegen:
                continue
            t, refs = {}, []
            for d in delen[1:]:
                if d[0] == 'T':
                    t = tags_van(d[1:])
                elif d[0] == 'N' and len(d) > 1:
                    refs = [int(r[1:]) for r in d[1:].split(',') if r]
            if t.get('highway') in STANDAARD_KMH and len(refs) >= 2:
                wegen[wid] = (t, refs)
    p.wait()
    if p.returncode:
        sys.exit('osmium cat mislukte voor %s' % pad)


def snelheid(t):
    hw = t.get('highway')
    ms = (t.get('maxspeed') or '').strip().lower()
    m = re.match(r'^(\d+)\s*(mph)?', ms)
    if m:
        v = int(m.group(1))
        if m.group(2):
            v = round(v * 1.609)
    elif ms in ('none', 'signals') or ms.endswith(':motorway'):
        v = MAX_KMH if hw == 'motorway' else STANDAARD_KMH[hw]
    else:
        v = STANDAARD_KMH[hw]
    return max(20, min(v, MAX_KMH))


def richting(t):
    """0 = beide richtingen, 1 = alleen vooruit, -1 = alleen achteruit (oneway=-1)."""
    ow = (t.get('oneway') or '').lower()
    if ow == '-1':
        return -1
    if ow in ('yes', 'true', '1'):
        return 1
    if ow in ('no', 'false', '0'):
        return 0
    if t.get('highway') in ('motorway', 'motorway_link') or t.get('junction') in ('roundabout', 'circular'):
        return 1
    return 0


def afstand(a, b):
    la1, lo1 = a
    la2, lo2 = b
    f1, f2 = math.radians(la1), math.radians(la2)
    df, dl = f2 - f1, math.radians(lo2 - lo1)
    h = math.sin(df / 2) ** 2 + math.cos(f1) * math.cos(f2) * math.sin(dl / 2) ** 2
    return 2 * 6371008.8 * math.asin(min(1.0, math.sqrt(h)))


def bouw(knopen, wegen):
    """Netwerk maken: knopen = eindpunten + kruispunten; stukken ertussen."""
    gebruik = {}
    for t, refs in wegen.values():
        refs = [r for r in refs if r in knopen]
        for r in refs:
            gebruik[r] = gebruik.get(r, 0) + 1
        if refs:                                   # begin en eind zijn altijd een knoop
            gebruik[refs[0]] = gebruik.get(refs[0], 0) + 2
            gebruik[refs[-1]] = gebruik.get(refs[-1], 0) + 2
    nr = {}                                        # osm-id -> knoopnummer
    k_lat, k_lon = array.array('i'), array.array('i')

    def knoop(osm):
        i = nr.get(osm)
        if i is None:
            i = nr[osm] = len(k_lat)
            la, lo = knopen[osm]
            k_lat.append(int(round(la * 1e6)))
            k_lon.append(int(round(lo * 1e6)))
        return i

    van, naar, lengte, eerste = array.array('I'), array.array('I'), array.array('I'), array.array('I')
    aantal, kmh, vlag = array.array('H'), array.array('B'), array.array('B')
    v_lat, v_lon = array.array('i'), array.array('i')
    for t, refs in wegen.values():
        refs = [r for r in refs if r in knopen]
        if len(refs) < 2:
            continue
        r = richting(t)
        if r == -1:
            refs = refs[::-1]
        v = snelheid(t)
        hw = t.get('highway')
        f = (1 if r == 0 else 0) | (2 if hw.endswith('_link') else 0) | (4 if hw.startswith('trunk') else 0)
        start, m, vorm, sinds = refs[0], 0.0, [], 0.0
        for a, b in zip(refs, refs[1:]):
            d = afstand(knopen[a], knopen[b])
            m += d
            sinds += d
            if gebruik.get(b, 0) >= 2 or b == refs[-1]:
                if b != start:                       # geen stuk van een knoop naar zichzelf
                    van.append(knoop(start)); naar.append(knoop(b)); lengte.append(int(round(m)))
                    eerste.append(len(v_lat)); aantal.append(min(len(vorm), 65535)); kmh.append(v); vlag.append(f)
                    for p in vorm[:65535]:
                        v_lat.append(int(round(knopen[p][0] * 1e6))); v_lon.append(int(round(knopen[p][1] * 1e6)))
                start, m, vorm, sinds = b, 0.0, [], 0.0
            elif sinds >= VORM_STAP_M:
                vorm.append(b)
                sinds = 0.0
    return {'k_lat': k_lat, 'k_lon': k_lon, 'van': van, 'naar': naar, 'lengte': lengte, 'eerste': eerste,
            'aantal': aantal, 'kmh': kmh, 'vlag': vlag, 'v_lat': v_lat, 'v_lon': v_lon}


def schrijf(net, doel):
    """Het netwerk als snelweg.bin.gz (zie de uitleg bovenaan). Geeft (bytes ingepakt, bytes uitgepakt)."""
    def pad4(b):
        return b + b'\0' * ((-len(b)) % 4)
    n, w, p = len(net['k_lat']), len(net['van']), len(net['v_lat'])
    for a in net.values():                           # little-endian, ook op een (zeldzame) big-endian machine
        if sys.byteorder != 'little':
            a.byteswap()
    data = struct.pack('<4sHHIII', b'HMSW', 1, 0, n, w, p)
    data += net['k_lat'].tobytes() + net['k_lon'].tobytes()
    data += net['van'].tobytes() + net['naar'].tobytes() + net['lengte'].tobytes() + net['eerste'].tobytes()
    data += pad4(net['aantal'].tobytes()) + pad4(net['kmh'].tobytes()) + pad4(net['vlag'].tobytes())
    data += net['v_lat'].tobytes() + net['v_lon'].tobytes()
    with gzip.open(doel, 'wb', compresslevel=9) as f:
        f.write(data)
    import os
    return os.path.getsize(doel), len(data)


def maak(extracten, doel):
    knopen, wegen = {}, {}
    for pad in extracten:
        lees(pad, knopen, wegen)
    net = bouw(knopen, wegen)
    ingepakt, uitgepakt = schrijf(net, doel)
    km = sum(net['lengte']) / 1000
    return {'knopen': len(net['k_lat']), 'stukken': len(net['van']), 'vormpunten': len(net['v_lat']),
            'km': int(round(km)), 'bytes': ingepakt, 'uitgepakt': uitgepakt}


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('extracten', nargs='+')
    ap.add_argument('-o', '--uit', default='snelweg.bin.gz')
    a = ap.parse_args()
    print(maak(a.extracten, a.uit))
