"""convert_algg_to_gguf: V8 自演化引擎自动补全的模块说明（self_code 生成，纯增量、可回滚）。"""
import pathlib, struct, sys
import numpy as np
__all__ = ["parse_algg", "build_gguf_tensors", "convert_algg_to_gguf"]

GGML_TYPE = {0:'F32',1:'F16',2:'Q4_0',3:'Q4_1',4:'Q5_0',5:'Q5_1',6:'Q8_0',7:'Q8_1',8:'Q2_K',9:'Q3_K',10:'Q4_K',11:'Q5_K',12:'Q6_K',13:'Q8_K',14:'IQ2_XXS',15:'IQ2_XS',16:'IQ3_XXS',17:'IQ1_S',18:'IQ4_NL',19:'IQ3_S',20:'IQ2_S',21:'IQ4_XS',22:'I8',23:'I16',24:'I32',25:'I64',26:'F64',27:'IQ1_M',28:'BF16'}
TYPE_SIZE = {0:4,1:2,2:18,3:20,4:22,5:24,6:34,7:36,8:72,9:80,10:88,11:96,12:104,13:112,14:70,15:74,16:72,17:34,18:44,19:46,20:54,21:58,22:1,23:2,24:4,25:8,26:8,27:70,28:2}
TYPE_BLOCK = {0:1,1:1,2:32,3:32,4:32,5:32,6:32,7:32,8:256,9:256,10:256,11:256,12:256,13:256,14:256,15:256,16:256,17:256,18:256,19:256,20:256,21:256,22:1,23:1,24:1,25:1,26:1,27:256,28:1}

def parse_algg(path):
    d = pathlib.Path(path).read_bytes()
    off = 0
    assert d[0:4] == b'algg'
    off += 4 + 4 + 4 + 4  # magic, version, n_tensors, n_trainable
    tensors = []
    while off + 20 <= len(d):
        n_dims = struct.unpack_from('<I', d, off)[0]; off += 4
        if n_dims > 8 or n_dims == 0: raise ValueError(f'bad n_dims at {off-4}')
        name_len = struct.unpack_from('<I', d, off)[0]; off += 4
        if name_len > 512: raise ValueError(f'bad name_len at {off-4}')
        typ = struct.unpack_from('<I', d, off)[0]; off += 4
        ne = struct.unpack_from(f'<{n_dims}I', d, off); off += 4*n_dims
        name = d[off:off+name_len].decode('utf-8'); off += name_len
        off = (off + 31) & ~31
        n_elems = 1
        for e in ne: n_elems *= e
        n_blocks = (n_elems + TYPE_BLOCK.get(typ,1) - 1) // TYPE_BLOCK.get(typ,1)
        data_size = n_blocks * TYPE_SIZE.get(typ, 4) if typ >= 2 else n_elems * TYPE_SIZE.get(typ, 4)
        tensors.append({'name':name,'type':typ,'ne':list(ne),'data_off':off,'size':data_size})
        off += data_size
        if off > len(d): raise ValueError('overflow at '+name)
    return d, tensors

def build_gguf_tensors(data, tensors):
    """Prepare GGUF tensors: rename .loraA/B -> .lora_a/b with llama.cpp conventions.
    Base token_embd.weight is stored as [n_embd, n_vocab] and expects flipped pair:
    lora_a holds [r, n_vocab] (old B), lora_b holds [r, n_embd] (old A), no transpose.
    Other weights expect lora_a=[in, r] (old A transposed) and lora_b=[r, out] (old B as-is)."""
    items = []
    for t in tensors:
        nm = t['name']
        is_a = nm.endswith('.loraA')
        is_b = nm.endswith('.loraB')
        if is_a: base = nm[:-6]
        elif is_b: base = nm[:-6]
        else: base = nm
        blob = data[t['data_off']:t['data_off']+t['size']]
        ne = list(t['ne'])
        if base == 'token_embd.weight':
            # flipped: old loraA -> lora_b; old loraB -> lora_a; keep shapes
            suffix = '.lora_b' if is_a else '.lora_a'
        else:
            if is_a and t['type'] == 0:  # transpose [r, in] -> [in, r]
                r, in_dim = ne[0], ne[1]
                arr = np.frombuffer(blob, dtype='<f4').reshape(r, in_dim).T.copy()
                blob = arr.tobytes()
                ne = [in_dim, r]
            suffix = '.lora_a' if is_a else '.lora_b'
        items.append({'name': base + suffix, 'ne': ne, 'type': t['type'], 'blob': blob, 'size': len(blob)})
    return items

def convert_algg_to_gguf(src, dst, meta=None):
    data, tensors = parse_algg(src)
    items = build_gguf_tensors(data, tensors)
    out = bytearray()
    # header
    out += b'GGUF'
    out += struct.pack('<I', 3)            # version
    out += struct.pack('<Q', len(items))   # n_tensors
    kvs = meta or {}
    out += struct.pack('<Q', len(kvs))     # n_kv
    for k, v in kvs.items():
        kb = k.encode('utf-8')
        out += struct.pack('<Q', len(kb)) + kb
        if isinstance(v, str):
            vb = v.encode('utf-8')
            out += struct.pack('<I', 8) + struct.pack('<Q', len(vb)) + vb
        elif isinstance(v, bool):
            out += struct.pack('<I', 7) + struct.pack('<?', v)
        elif isinstance(v, int):
            out += struct.pack('<I', 10) + struct.pack('<Q', v)
        elif isinstance(v, float):
            out += struct.pack('<I', 6) + struct.pack('<f', v)
    # compute data region start
    header_end = len(out)
    info_size = 0
    for t in items:
        nb = t['name'].encode('utf-8')
        info_size += 8 + len(nb) + 4 + 8*len(t['ne']) + 4 + 8
    data_start = (header_end + info_size + 31) & ~31
    # write tensor infos (GGUF v3: name, n_dims, ne[], type, offset; offset relative to data section start)
    off = 0
    for t in items:
        nb = t['name'].encode('utf-8')
        out += struct.pack('<Q', len(nb))
        out += nb
        out += struct.pack('<I', len(t['ne']))
        for e in t['ne']:
            out += struct.pack('<Q', e)
        out += struct.pack('<I', t['type'])
        out += struct.pack('<Q', off)
        off += t['size']
        off = (off + 31) & ~31
    # pad header to data_start
    while len(out) < data_start:
        out += b'\x00'
    # copy tensor data
    for t in items:
        out += t['blob']
        pad = (32 - (len(out) % 32)) % 32
        out += b'\x00' * pad
    pathlib.Path(dst).write_bytes(out)
    return len(items), len(out)

if __name__ == '__main__':
    src = sys.argv[1] if len(sys.argv) > 1 else r'tools\llama_cpp\_smoke_lora.gguf'
    dst = sys.argv[2] if len(sys.argv) > 2 else r'temp\_smoke_lora_gguf.gguf'
    n, size = convert_algg_to_gguf(src, dst, meta={'general.type': 'adapter', 'general.architecture': 'qwen2', 'adapter.type': 'lora', 'adapter.lora.alpha': 1.0})
    print(f'converted {n} tensors -> {dst} ({size/1048576:.2f} MB)')
