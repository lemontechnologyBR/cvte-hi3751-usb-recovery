#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
montar_firmware_cvte.py
=======================
Monta um arquivo de atualizacao USB ("allupgrade_*.bin") para placas CVTE com
SoC HiSilicon Hi3751V350 (TP.SK529T.PB851 / Audisat AD-43Q) a partir de um
dump das particoes da eMMC.

O formato foi levantado por engenharia reversa do proprio bootloader do dump
(fastboot.img / slaveboot.img, rotina "hisi_file_*"):

  CABECALHO (big-endian, tamanho 0x34 + 0x20*N, maximo 0x800)
    0x00  "LOAD"
    0x04  CRC do cabecalho (CRC-32/MPEG-2, calculado com este campo zerado)
    0x08  tamanho do cabecalho
    0x0C  tamanho total do arquivo (64 bits)
    0x14  numero de fabricantes (1)
    0x16  vendor_id, hard_version, soft_version, sn_ini, sn_fim,
          download_type, reservado            (7 x u32)
    0x32  numero de particoes (u16)
    0x34  N entradas de 0x20 bytes:
          tamanho_img(u32) offset_no_arquivo(u32)
          end_inicial_flash(u64) end_final_flash(u64)
          tipo_flash(u32 = 2 eMMC) indice(u32 = 0)
  DADOS, para cada particao, em "offset_no_arquivo":
    tamanho_img(u32 BE)  CRC-32/MPEG-2 dos dados(u32 BE)  dados...

  Os dados podem ser a imagem crua da particao ou uma imagem "Android sparse"
  (o gravador detecta sozinho pela assinatura 0xED26FF3A).

O gravador do bootloader le o arquivo em blocos de 16 MB e tem dois defeitos
no tratamento de imagens sparse (cabecalho de chunk cortado entre dois blocos
e valor de FILL cortado). Este script posiciona os chunks de forma que isso
nunca aconteca e, no fim, SIMULA o gravador (mesma logica do bootloader) e
confere o md5 do que seria gravado contra as imagens originais.

Uso:
  python3 montar_firmware_cvte.py --dump PASTA_DO_DUMP --out ARQUIVO.bin \
      --parts system:sparse,vendor:sparse,misc:wipe --soft-version 1014152830

  Modos por particao:
    nome:raw     imagem crua (nome.img inteiro)
    nome:sparse  imagem convertida para Android sparse (blocos zerados viram FILL)
    misc:wipe    misc com o comando "boot-recovery / --wipe_data" (reset de fabrica)
    misc:zero    misc zerado (cancela qualquer comando pendente de recovery)
"""
import argparse
import hashlib
import json
import os
import struct
import sys
import time
import zlib

BUF = 16 << 20            # bloco de leitura do gravador (this->data.img_alloc_len)
BLK = 4096                # bloco do sparse
SPARSE_MAGIC = 0xED26FF3A
CHUNK_RAW, CHUNK_FILL, CHUNK_DONT_CARE = 0xCAC1, 0xCAC2, 0xCAC3
FLASH_TYPE_EMMC = 2
EXIT_MORE = 75            # ainda ha trabalho: rode de novo com o mesmo --state

_REV8 = bytes(int('{:08b}'.format(i)[::-1], 2) for i in range(256))


def _rev32(x):
    return int('{:032b}'.format(x & 0xFFFFFFFF)[::-1], 2)


class Crc32Mpeg2:
    """CRC-32/MPEG-2 (poly 0x04C11DB7, init 0xFFFFFFFF, sem reflexao, sem xor
    final) -- o mesmo da rotina em 0x14030ce4 do slaveboot.  Implementado
    sobre zlib.crc32 (refletido) invertendo os bits de cada byte."""

    def __init__(self, state=0):
        self.z = state

    def update(self, data):
        self.z = zlib.crc32(bytes(data).translate(_REV8), self.z)
        return self

    def value(self):
        return _rev32(self.z ^ 0xFFFFFFFF)


def crc32_mpeg2_ref(data, crc=0xFFFFFFFF):
    """Implementacao bit a bit, so para conferir a de cima."""
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if crc & 0x80000000 else (crc << 1) & 0xFFFFFFFF
    return crc


# --------------------------------------------------------------------------
# tabela de particoes (blkdevparts do bootargs)
# --------------------------------------------------------------------------
# Tabelas de particao conhecidas (blkdevparts do bootargs), para quem nao tem dump.
BOARDS = {
    # CVTE TP.SK529T.PB851 / Hi3751V350 / 8GB eMMC / Android 14 (Audisat AD-43Q)
    'sk529t_pb851': '1M(fastboot),1M(bootargs),1M(bootargsbak),2M(slaveboot),40M(recovery),'
                    '8M(panelparam),2M(deviceinfo),40M(logo),40M(boot),1M(dtbo),2M(atf),'
                    '8M(trustedcore),10M(securestore),1M(versioninfo),1M(misc),10M(bootmusic),'
                    '10M(bootmusicsec),80M(tconparam),4M(demura),10M(factorydata),1548M(system),'
                    '500M(vendor),50M(atv),60M(log),900M(cache),1M(ramdisk),-(userdata)',
}


def parse_blkdevparts(bootargs_img=None, spec=None):
    if spec is None:
        data = open(bootargs_img, 'rb').read()
        i = data.find(b'blkdevparts=mmcblk0:')
        if i < 0:
            raise SystemExit('blkdevparts nao encontrado em ' + bootargs_img)
        s = data[i + len(b'blkdevparts=mmcblk0:'):]
        s = s.split(b' ')[0].split(b'\0')[0].decode('ascii')
    else:
        s = spec
    table, off = {}, 0
    order = []
    for item in s.split(','):
        size_s, rest = item.split('(', 1)
        name = rest.split(')')[0]
        if size_s == '-':
            size = None
        else:
            mult = {'K': 1 << 10, 'M': 1 << 20, 'G': 1 << 30}[size_s[-1].upper()]
            size = int(size_s[:-1]) * mult
        table[name] = (off, size)
        order.append(name)
        if size is None:
            break
        off += size
    return table, order


def misc_image(size, wipe):
    img = bytearray(size)
    if wipe:
        # igual ao que o proprio fastboot grava em 0x10c425c4
        cmd = b'boot-recovery'
        rec = b'recovery\n--wipe_data\n'
        img[0:len(cmd)] = cmd
        img[0x40:0x40 + len(rec)] = rec
    return bytes(img)


# --------------------------------------------------------------------------
# sparse: mapa de zeros -> plano de chunks
# --------------------------------------------------------------------------
def scan_nonzero_map(path):
    """bytearray com 1 por bloco de 4K que tem algum byte != 0"""
    size = os.path.getsize(path)
    if size % BLK:
        raise SystemExit('%s: tamanho nao e multiplo de 4096' % path)
    out = bytearray(size // BLK)
    zero_blk = bytes(BLK)
    step = 1024 * BLK
    zero_step = bytes(step)
    with open(path, 'rb') as f:
        i = 0
        while True:
            b = f.read(step)
            if not b:
                break
            n = len(b) // BLK
            if b == zero_step[:len(b)]:
                i += n
                continue
            for k in range(n):
                if b[k * BLK:(k + 1) * BLK] != zero_blk:
                    out[i + k] = 1
            i += n
    return out


def runs_from_map(nzmap, min_fill):
    """[(kind, start, n)] com kind 'raw'|'fill'; zeros curtos ficam dentro do raw"""
    runs = []
    n = len(nzmap)
    i = 0
    while i < n:
        j = i
        v = nzmap[i]
        while j < n and nzmap[j] == v:
            j += 1
        runs.append(['raw' if v else 'fill', i, j - i])
        i = j
    # zeros curtos -> raw
    for r in runs:
        if r[0] == 'fill' and r[2] < min_fill:
            r[0] = 'raw'
    merged = []
    for r in runs:
        if merged and merged[-1][0] == r[0]:
            merged[-1][2] += r[2]
        else:
            merged.append(list(r))
    return merged


def _hdr_len(kind):
    return 12 if kind == 'raw' else 16


def _bad(pos, length, buf):
    """True se algum limite de bloco de leitura B = k*buf (k >= 1) cai em
    [pos, pos+length] (inclusive nas duas pontas, por seguranca)."""
    k = -(-pos // buf)
    if k == 0:
        k = 1
    return k * buf <= pos + length


def plan_chunks(runs, buf):
    """Divide chunks RAW ate nenhum cabecalho (12 bytes, ou 16 no FILL) tocar um
    limite de bloco de leitura do gravador."""
    chunks = [list(r) for r in runs]
    guard = 0
    while True:
        pos = 28
        bad_i = -1
        for i, (kind, start, n) in enumerate(chunks):
            if _bad(pos, _hdr_len(kind), buf):
                bad_i = i
                break
            pos += 12 + n * BLK if kind == 'raw' else 16
        if bad_i < 0:
            return chunks
        guard += 1
        if guard > 100000:
            raise SystemExit('nao consegui posicionar os chunks')
        j = bad_i - 1
        while j >= 0 and not (chunks[j][0] == 'raw' and chunks[j][2] >= 2):
            j -= 1
        if j < 0:
            raise SystemExit('sem chunk RAW anterior para ajustar')
        kind, start, n = chunks[j]
        chunks[j] = ['raw', start, n - 1]
        chunks.insert(j + 1, ['raw', start + n - 1, 1])


def sparse_segments(path, chunks, total_blks):
    """lista de segmentos ('b', bytes) | ('f', path, off, len) e tamanho total"""
    segs = [('b', struct.pack('<IHHHHIIII', SPARSE_MAGIC, 1, 0, 28, 12, BLK,
                              total_blks, len(chunks), 0))]
    for kind, start, n in chunks:
        if kind == 'raw':
            segs.append(('b', struct.pack('<HHII', CHUNK_RAW, 0, n, 12 + n * BLK)))
            segs.append(('f', path, start * BLK, n * BLK))
        else:
            segs.append(('b', struct.pack('<HHII', CHUNK_FILL, 0, n, 16) + b'\0\0\0\0'))
    return segs


def seg_len(seg):
    return len(seg[1]) if seg[0] == 'b' else seg[3]


# --------------------------------------------------------------------------
# cabecalho do arquivo
# --------------------------------------------------------------------------
def build_header(parts, file_len, ident):
    n = len(parts)
    hdr_len = 0x16 + 0x1E + 0x20 * n
    if not 0x50 <= hdr_len <= 0x800:
        raise SystemExit('numero de particoes fora do limite do cabecalho')
    h = bytearray()
    h += b'LOAD' + struct.pack('>IIQH', 0, hdr_len, file_len, 1)
    h += struct.pack('>7IH', ident['vendor_id'], ident['hard_version'],
                     ident['soft_version'], ident['sn_begin'], ident['sn_end'],
                     ident['download_type'], 0, n)
    for p in parts:
        h += struct.pack('>IIQQII', p['img_length'], p['offset'], p['begin'],
                         p['end'], FLASH_TYPE_EMMC, 0)
    assert len(h) == hdr_len
    crc = Crc32Mpeg2().update(h).value()
    h[4:8] = struct.pack('>I', crc)
    return bytes(h)


# --------------------------------------------------------------------------
# planejamento
# --------------------------------------------------------------------------
def make_plan(args):
    if args.board:
        table, _ = parse_blkdevparts(spec=BOARDS[args.board])
    else:
        table, _ = parse_blkdevparts(os.path.join(args.dump, 'bootargs.img'))
    specs = []
    for item in args.parts.split(','):
        name, _, mode = item.partition(':')
        mode = mode or 'raw'
        if name not in table:
            raise SystemExit('particao desconhecida: ' + name)
        begin, size = table[name]
        if size is None:
            raise SystemExit('particao sem tamanho fixo: ' + name)
        if name in PROTECTED and not args.allow_protected:
            raise SystemExit('particao %s e de bootloader/calibracao/chaves; '
                             'use --allow-protected se tiver certeza' % name)
        specs.append((name, mode, begin, size))

    parts = []
    for name, mode, begin, size in specs:
        p = {'name': name, 'mode': mode, 'begin': begin, 'end': begin + size,
             'part_size': size}
        img = os.path.join(args.dump, name + '.img')
        if mode in ('wipe', 'zero'):
            if name != 'misc':
                raise SystemExit('modo %s so vale para misc' % mode)
            data = misc_image(size, mode == 'wipe')
            p['segs'] = [['L', mode, size]]
            p['img_length'] = size
            p['src_md5'] = hashlib.md5(data).hexdigest()
        elif mode == 'raw':
            fsz = os.path.getsize(img)
            if fsz != size:
                raise SystemExit('%s: tamanho %d difere da particao (%d)' % (img, fsz, size))
            p['segs'] = [['f', img, 0, fsz]]
            p['img_length'] = fsz
            p['src_md5'] = None
        elif mode == 'sparse':
            fsz = os.path.getsize(img)
            if fsz != size:
                raise SystemExit('%s: tamanho %d difere da particao (%d)' % (img, fsz, size))
            print('  analisando %s ...' % name, flush=True)
            nz = scan_nonzero_map(img)
            runs = runs_from_map(nz, args.min_fill)
            chunks = plan_chunks(runs, BUF)
            segs = sparse_segments(img, chunks, len(nz))
            p['segs'] = [[s[0], s[1].hex()] if s[0] == 'b' else list(s) for s in segs]
            p['img_length'] = sum(seg_len(s) for s in segs)
            p['src_md5'] = None
            p['chunks'] = len(chunks)
            p['raw_blocks'] = sum(c[2] for c in chunks if c[0] == 'raw')
            p['fill_blocks'] = sum(c[2] for c in chunks if c[0] == 'fill')
        else:
            raise SystemExit('modo desconhecido: ' + mode)
        parts.append(p)

    hdr_len = 0x16 + 0x1E + 0x20 * len(parts)
    off = hdr_len
    for p in parts:
        p['offset'] = off
        off += 8 + p['img_length']
    file_len = off
    if file_len >= 0x7FFFFFFF:
        raise SystemExit('arquivo passaria de 2 GiB (%d bytes); divida em dois' % file_len)
    ident = {'vendor_id': args.vendor_id, 'hard_version': args.hard_version,
             'soft_version': args.soft_version, 'sn_begin': 0,
             'sn_end': 0xFFFFFFFF, 'download_type': 0}
    return {'parts': parts, 'file_len': file_len, 'ident': ident,
            'cur_part': 0, 'cur_seg': 0, 'cur_off': 0, 'crc_state': 0,
            'done_write': False, 'out': os.path.abspath(args.out)}


PROTECTED = {'fastboot', 'bootargs', 'bootargsbak', 'slaveboot', 'panelparam',
             'tconparam', 'demura', 'factorydata', 'deviceinfo', 'securestore'}


def seg_from_state(s):
    if s[0] == 'b':
        return ('b', bytes.fromhex(s[1]))
    if s[0] == 'L':
        return ('b', misc_image(s[2], s[1] == 'wipe'))
    return tuple(s)


# --------------------------------------------------------------------------
# escrita (retomavel)
# --------------------------------------------------------------------------
def save_state(state, path):
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(state, f)
    os.replace(tmp, path)


def write_out(state, state_path, budget):
    t0 = time.time()
    out = state['out']
    mode = 'r+b' if os.path.exists(out) else 'w+b'
    last_ckpt = time.time()
    with open(out, mode) as fo:
        while state['cur_part'] < len(state['parts']):
            p = state['parts'][state['cur_part']]
            crc = Crc32Mpeg2(state['crc_state'])
            base = p['offset'] + 8
            # posicao ja escrita dentro da imagem
            pos = sum(seg_len(seg_from_state(s)) for s in p['segs'][:state['cur_seg']]) + state['cur_off']
            fo.seek(base + pos)
            while state['cur_seg'] < len(p['segs']):
                seg = seg_from_state(p['segs'][state['cur_seg']])
                if seg[0] == 'b':
                    data = seg[1][state['cur_off']:]
                    fo.write(data)
                    crc.update(data)
                    state['cur_seg'] += 1
                    state['cur_off'] = 0
                else:
                    _, path, foff, flen = seg
                    with open(path, 'rb') as fi:
                        fi.seek(foff + state['cur_off'])
                        while state['cur_off'] < flen:
                            n = min(4 << 20, flen - state['cur_off'])
                            data = fi.read(n)
                            if len(data) != n:
                                raise SystemExit('leitura curta em ' + path)
                            fo.write(data)
                            crc.update(data)
                            state['cur_off'] += n
                            now = time.time()
                            if now - last_ckpt > 20 or (budget and now - t0 > budget):
                                fo.flush()
                                os.fsync(fo.fileno())
                                state['crc_state'] = crc.z
                                save_state(state, state_path)
                                last_ckpt = time.time()
                                if budget and now - t0 > budget:
                                    return False
                    state['cur_seg'] += 1
                    state['cur_off'] = 0
            # imagem completa: grava o cabecalho de 8 bytes dela
            c = crc.value()
            if c == 0:
                raise SystemExit('CRC zero em %s (o bootloader rejeita)' % p['name'])
            p['crc'] = c
            fo.seek(p['offset'])
            fo.write(struct.pack('>II', p['img_length'], c))
            state['cur_part'] += 1
            state['cur_seg'] = 0
            state['cur_off'] = 0
            state['crc_state'] = 0
            fo.flush()
            os.fsync(fo.fileno())
            save_state(state, state_path)
            print('  %-8s gravada no arquivo (%d bytes, crc %08x)' % (p['name'], p['img_length'], c), flush=True)
        hdr = build_header(state['parts'], state['file_len'], state['ident'])
        fo.seek(0)
        fo.write(hdr)
        fo.truncate(state['file_len'])
        fo.flush()
        os.fsync(fo.fileno())
    state['done_write'] = True
    save_state(state, state_path)
    return True


# --------------------------------------------------------------------------
# SIMULADOR do gravador do slaveboot (mesma logica do codigo desmontado)
# --------------------------------------------------------------------------
class SimError(Exception):
    pass


class SparseSim:
    """loader_burn_ext4sp_* (0x1402f898).  Reproduz inclusive as condicoes em
    que o codigo original falha, para garantir que o arquivo nunca as dispara."""

    def __init__(self, sink):
        self.sink = sink
        self.ctl = None

    @staticmethod
    def detect(buf):
        if len(buf) <= 0x1B:
            return False
        magic, major = struct.unpack_from('<IH', buf, 0)
        hs, cs = struct.unpack_from('<HH', buf, 8)
        return magic == SPARSE_MAGIC and major == 1 and hs == 0x1C and cs == 0x0C

    def burn(self, buf):
        r8, fp = 0, len(buf)
        if self.ctl is None:
            if not self.detect(buf):
                raise SimError('no found valid sparse header')
            (_, _, _, hs, cs, blk, total_blks, total_chunks, _) = struct.unpack_from('<IHHHHIIII', buf, 0)
            self.ctl = {'hs': hs, 'cs': cs, 'blk': blk, 'total_blks': total_blks,
                        'total_chunks': total_chunks, 'idx': -1, 'state': 0,
                        'partial': 0, 'done': 0, 'chdr': bytearray(12)}
            r8 += hs
            fp -= hs
        c = self.ctl
        while True:
            if c['state'] == 0:
                # 0x1402f9b4
                if c['cs'] > fp:
                    c['chdr'][0:fp] = buf[r8:r8 + fp]
                    c['partial'] += fp
                    c['state'] = 0
                    return
                if c['partial'] != 0:
                    raise SimError('cabecalho de chunk cortado entre blocos (bug do gravador original)')
                c['chdr'][0:12] = buf[r8:r8 + 12]
                ctype, _, csz, tsz = struct.unpack('<HHII', c['chdr'])
                ok = (ctype == CHUNK_FILL and c['cs'] + 4 == tsz) or \
                     (c['blk'] * csz + c['cs'] == tsz) or (c['cs'] == tsz)
                if not ok:
                    raise SimError('found invalid chunk index %d' % (c['idx'] + 1))
                c['state'] = 1
                c['partial'] = 0
                c['done'] = 0
                c['idx'] += 1
                r8 += c['cs']
                fp -= c['cs']
                continue
            if c['state'] != 1:
                return
            if c['idx'] >= c['total_chunks']:
                return
            ctype, _, csz, tsz = struct.unpack('<HHII', c['chdr'])
            if ctype == CHUNK_FILL:
                if fp <= 3:
                    raise SimError('CHUNK_TYPE_FILL: fill data must be 4 bytes (valor cortado)')
                pat = bytes(buf[r8:r8 + 4])
                blkbuf = pat * (c['blk'] // 4)
                big = blkbuf * 256
                left = csz
                while left >= 256:
                    self.sink(big)
                    left -= 256
                for _ in range(left):
                    self.sink(blkbuf)
                fp -= 4
                r8 += 4
                c['state'] = 0
                continue
            if ctype == CHUNK_DONT_CARE:
                raise SimError('DONT_CARE nao e usado por este script')
            if ctype == CHUNK_RAW:
                r6 = c['blk'] * csz - c['done']
                if r6 >= fp:
                    r6 = fp
                self.sink(buf[r8:r8 + r6])
                c['done'] += r6
                if r6 >= fp:
                    return
                r8 += r6
                fp -= r6
                c['state'] = 0
                continue
            raise SimError('invalid sparse chunk type %#x' % ctype)


def simulate(path, expect_md5, bufsize=BUF, verbose=True):
    """hisi_file_load_upgrade_image (0x14064098) + burn.  Devolve lista de
    (indice, begin, end, md5_do_que_seria_gravado, n_bytes)."""
    res = []
    fsize = os.path.getsize(path)
    with open(path, 'rb') as f:
        first = f.read(0x50)
        if len(first) != 0x50:
            raise SimError('get head failed')
        if first[:4] != b'LOAD':
            raise SimError('magic check failed')
        hdr_len = struct.unpack_from('>I', first, 8)[0]
        if not 0 <= hdr_len - 0x50 <= 0x7B0:
            raise SimError('check header len failed, header len=%d' % hdr_len)
        hdr = bytearray(first + f.read(hdr_len - 0x50))
        if len(hdr) != hdr_len:
            raise SimError('get head failed')
        stored = struct.unpack_from('>I', hdr, 4)[0]
        hdr[4:8] = b'\0\0\0\0'
        calc = crc32_mpeg2_ref(hdr)          # implementacao independente
        if calc != stored:
            raise SimError('header crc check failed act %08x calc %08x' % (stored, calc))
        file_len = struct.unpack_from('>Q', hdr, 0xC)[0]
        manu = struct.unpack_from('>H', hdr, 0x14)[0]
        if manu != 1:
            raise SimError('manu_num != 1')
        vid, hard, soft, sn0, sn1, dl, _rsv, nparts = struct.unpack_from('>7IH', hdr, 0x16)
        if verbose:
            print('  cabecalho ok: len=0x%x file_len=%d (real %d) vendor=%d hard=0x%x soft=%d particoes=%d'
                  % (hdr_len, file_len, fsize, vid, hard, soft, nparts))
        if file_len != fsize:
            raise SimError('file_len do cabecalho difere do tamanho real')
        ddr, year = (hard >> 12) & 0xF, hard & 0xFFF
        if (year <= 0x7E7 and soft <= 0x41EE7077) or year == 1 or ddr != 5:
            raise SimError('a checagem de versao do fastboot (0x10c4220c) recusaria este cabecalho')
        for i in range(nparts):
            ln, off, begin, end, ftype, findex = struct.unpack_from('>IIQQII', hdr, 0x34 + 0x20 * i)
            if ftype != 2 or (findex >> 16) != 0:
                raise SimError('flash_type/index invalidos')
            if end <= begin or (begin | (end - begin)) & 0x1FF:
                raise SimError('enderecos de flash invalidos')
            if off + 8 + ln > fsize:
                raise SimError('imagem %d passa do fim do arquivo' % i)
            f.seek(off)
            head = f.read(8)
            if len(head) != 8:
                raise SimError('leitura do cabecalho da imagem %d' % i)
            atc = struct.unpack_from('>I', head, 4)[0]
            parts, rem = divmod(ln, bufsize)
            md5 = hashlib.md5()
            nout = [0]

            def sink(b, md5=md5, nout=nout):
                md5.update(b)
                nout[0] += len(b)

            burner = [None]

            def burn(buf):
                if len(buf) == 0:
                    return
                if burner[0] is None:
                    if SparseSim.detect(buf):
                        sp = SparseSim(sink)
                        burner[0] = sp.burn
                        burner.append(sp)
                    else:
                        burner[0] = sink
                burner[0](buf)

            crc = 0xFFFFFFFF
            zc = Crc32Mpeg2()
            for _ in range(parts):
                buf = f.read(bufsize)
                if len(buf) != bufsize:
                    raise SimError('leitura curta')
                zc.update(buf)
                burn(buf)
            buf = f.read(rem)
            if len(buf) != rem:
                raise SimError('leitura curta')
            zc.update(buf)
            crc = zc.value()
            if crc == 0 or atc == 0:
                raise SimError('crc nulo')
            if crc != atc:
                raise SimError('get partion %d crc check failed calc %08x atc %08x' % (i, crc, atc))
            burn(buf)
            if len(burner) > 1:
                sp = burner[1]
                c = sp.ctl
                if c['idx'] + 1 != c['total_chunks'] or c['state'] not in (0, 1):
                    raise SimError('sparse: nem todos os chunks foram consumidos')
                if nout[0] != c['total_blks'] * c['blk']:
                    raise SimError('sparse: bytes gravados != total_blks')
                kind = 'sparse'
            else:
                kind = 'raw'
            if nout[0] > end - begin:
                raise SimError('imagem %d maior que a particao' % i)
            res.append({'index': i, 'begin': begin, 'end': end, 'md5': md5.hexdigest(),
                        'bytes': nout[0], 'kind': kind, 'img_length': ln})
            if verbose:
                print('  particao %d: flash 0x%09x-0x%09x  %s  %d bytes no arquivo -> %d bytes gravados  md5 %s'
                      % (i, begin, end, kind, ln, nout[0], md5.hexdigest()), flush=True)
    if expect_md5:
        for r, (name, want) in zip(res, expect_md5):
            if want and r['md5'] != want:
                raise SimError('md5 de %s difere: %s != %s' % (name, r['md5'], want))
    return res


def md5_file(path):
    h = hashlib.md5()
    with open(path, 'rb') as f:
        while True:
            b = f.read(8 << 20)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--dump', help='pasta com as imagens .img do dump')
    ap.add_argument('--board', choices=sorted(BOARDS), help='usa a tabela de particoes conhecida desta placa (dispensa o dump para misc:wipe/misc:zero)')
    ap.add_argument('--out', help='arquivo .bin de saida')
    ap.add_argument('--parts', help='lista nome:modo separada por virgula')
    ap.add_argument('--soft-version', type=int, help='versao (MMDDhhmmss); precisa ser diferente da gravada na TV')
    ap.add_argument('--vendor-id', type=int, default=3)
    ap.add_argument('--hard-version', type=lambda x: int(x, 0), default=0x57E9)
    ap.add_argument('--min-fill', type=int, default=16, help='menor sequencia de blocos zerados que vira FILL')
    ap.add_argument('--state', help='arquivo de estado (permite retomar)')
    ap.add_argument('--budget', type=float, default=0, help='segundos por execucao (0 = sem limite)')
    ap.add_argument('--allow-protected', action='store_true')
    ap.add_argument('--verify-only', help='so simula o gravador sobre um .bin existente')
    args = ap.parse_args()

    assert Crc32Mpeg2().update(b'123456789').value() == 0x0376E6E7 == crc32_mpeg2_ref(b'123456789')

    if args.verify_only:
        simulate(args.verify_only, None)
        print('OK')
        return 0

    if not (args.out and args.parts and args.soft_version):
        ap.error('faltam --out --parts --soft-version')
    if not args.dump and not args.board:
        ap.error('informe --dump (pasta do dump) ou --board (placa conhecida)')
    needs_img = any(not x.endswith((':wipe', ':zero')) for x in args.parts.split(','))
    if needs_img and not args.dump:
        ap.error('particoes raw/sparse precisam de --dump com os arquivos .img')
    args.dump = args.dump or '.'
    state_path = args.state or (args.out + '.estado.json')
    if os.path.exists(state_path):
        state = json.load(open(state_path))
    else:
        print('planejando ...', flush=True)
        state = make_plan(args)
        save_state(state, state_path)
        for p in state['parts']:
            extra = ''
            if p['mode'] == 'sparse':
                extra = '  (%d chunks, %d blocos de dados, %d blocos zerados)' % (p['chunks'], p['raw_blocks'], p['fill_blocks'])
            print('  %-8s %-6s flash 0x%09x-0x%09x  offset no arquivo %d  %d bytes%s'
                  % (p['name'], p['mode'], p['begin'], p['end'], p['offset'], p['img_length'], extra))
        print('  tamanho final: %d bytes (%.1f MB)' % (state['file_len'], state['file_len'] / 1048576))
    if not state['done_write']:
        print('gravando %s ...' % state['out'], flush=True)
        if not write_out(state, state_path, args.budget):
            p = state['parts'][state['cur_part']]
            print('  pausa (limite de tempo) em %s; rode de novo para continuar' % p['name'])
            return EXIT_MORE
    if not state.get('verified'):
        print('simulando o gravador do bootloader sobre o arquivo final ...', flush=True)
        expect = []
        for p in state['parts']:
            if p.get('src_md5'):
                expect.append((p['name'], p['src_md5']))
            else:
                expect.append((p['name'], md5_file(os.path.join(args.dump, p['name'] + '.img'))))
        res = simulate(state['out'], expect)
        for r, p in zip(res, state['parts']):
            if r['begin'] != p['begin'] or r['end'] != p['end']:
                raise SystemExit('enderecos divergentes')
        state['verified'] = True
        save_state(state, state_path)
        print('VERIFICADO: o conteudo que o bootloader gravaria e identico (md5) as imagens de origem.')
    print('pronto: %s (%d bytes)' % (state['out'], state['file_len']))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except SimError as e:
        print('FALHA NA SIMULACAO:', e)
        sys.exit(2)
