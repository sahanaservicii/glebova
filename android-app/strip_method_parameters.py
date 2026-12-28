#!/usr/bin/env python3
"""Убирает атрибут MethodParameters из .class файлов.

Зачем: javac 21 помечает synthetic-параметр внешнего класса в анонимных/внутренних
классах записью MethodParameters с пустым именем, на которой падает d8 из
build-tools 34 (NPE в String.length). Для работы приложения этот атрибут не нужен.
Использование: strip_method_parameters.py file.class [file.class ...]
"""
import struct
import sys


def strip(data: bytes) -> bytes:
    pos = 0

    def u1():
        nonlocal pos
        v = data[pos]
        pos += 1
        return v

    def u2():
        nonlocal pos
        v = struct.unpack_from('>H', data, pos)[0]
        pos += 2
        return v

    def u4():
        nonlocal pos
        v = struct.unpack_from('>I', data, pos)[0]
        pos += 4
        return v

    if data[:4] != b'\xca\xfe\xba\xbe':
        raise ValueError('не class-файл')
    header = data[:8]
    pos = 8
    cp_count = u2()
    cp_start = pos
    utf8 = {}
    i = 1
    while i < cp_count:
        tag = u1()
        if tag == 1:
            ln = u2()
            s = data[pos:pos + ln].decode('utf-8', 'replace')
            utf8[i] = s
            pos += ln
        elif tag in (3, 4):
            pos += 4
        elif tag in (5, 6):
            pos += 8
            i += 1
        elif tag in (7, 8, 16, 19, 20):
            pos += 2
        elif tag in (9, 10, 11, 12, 17, 18):
            pos += 4
        elif tag == 15:
            pos += 3
        else:
            raise ValueError(f'неизвестный тег константы {tag} в позиции {pos}')
        i += 1
    cp_end = pos
    out = bytearray(header)
    out += struct.pack('>H', cp_count)
    out += data[cp_start:cp_end]
    out += data[cp_end:cp_end + 6]  # access, this, super
    pos = cp_end + 6
    if_count = u2()
    out += struct.pack('>H', if_count)
    out += data[pos:pos + 2 * if_count]
    pos += 2 * if_count

    def copy_attrs(count, is_method):
        nonlocal pos
        kept = []
        for _ in range(count):
            name_idx = u2()
            ln = u4()
            body = data[pos:pos + ln]
            pos += ln
            name = utf8.get(name_idx, '')
            if is_method and name == 'MethodParameters':
                continue
            kept.append(struct.pack('>HI', name_idx, ln) + body)
        return kept

    for section_is_method in (False, True):
        cnt = u2()
        entries = []
        for _ in range(cnt):
            head = data[pos:pos + 6]
            pos += 6
            ac = u2()
            attrs = copy_attrs(ac, section_is_method)
            entries.append(head + struct.pack('>H', len(attrs)) + b''.join(attrs))
        out += struct.pack('>H', cnt) + b''.join(entries)

    ac = u2()
    attrs = copy_attrs(ac, False)
    out += struct.pack('>H', len(attrs)) + b''.join(attrs)
    if pos != len(data):
        raise ValueError('лишние байты в конце class-файла')
    return bytes(out)


def main(paths):
    for p in paths:
        with open(p, 'rb') as f:
            src = f.read()
        dst = strip(src)
        with open(p, 'wb') as f:
            f.write(dst)
        print(f'strip: {p} ({len(src)} -> {len(dst)} байт)')


if __name__ == '__main__':
    main(sys.argv[1:])
