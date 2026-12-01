use std::fmt::Debug;
use std::hash::Hash;

/// Fixed- or dynamic-width packed u64 bitset with zero PyO3 dependencies.
pub trait BitSet: Clone + PartialEq + Eq + Hash + Send + Sync + Debug + 'static {
    fn zero(words: usize) -> Self;
    fn zero_like(&self) -> Self;
    fn from_le_bytes(bytes: &[u8], words: usize) -> Self;
    fn to_le_bytes(&self, out_bytes: usize) -> Vec<u8>;
    fn words(&self) -> &[u64];
    fn words_mut(&mut self) -> &mut [u64];

    #[inline]
    fn test(&self, bit: usize) -> bool {
        let wi = bit >> 6;
        let ws = self.words();
        wi < ws.len() && ((ws[wi] >> (bit & 63)) & 1) != 0
    }

    #[inline]
    fn set(&mut self, bit: usize) {
        let wi = bit >> 6;
        let ws = self.words_mut();
        if wi < ws.len() {
            ws[wi] |= 1u64 << (bit & 63);
        }
    }

    #[inline]
    fn clear(&mut self, bit: usize) {
        let wi = bit >> 6;
        let ws = self.words_mut();
        if wi < ws.len() {
            ws[wi] &= !(1u64 << (bit & 63));
        }
    }

    #[inline]
    fn is_zero(&self) -> bool {
        self.words().iter().all(|&w| w == 0)
    }

    #[inline]
    fn count_ones(&self) -> u32 {
        self.words().iter().map(|w| w.count_ones()).sum()
    }

    #[inline]
    fn count_and(&self, rhs: &Self) -> u32 {
        self.words()
            .iter()
            .zip(rhs.words().iter())
            .map(|(&a, &b)| (a & b).count_ones())
            .sum()
    }

    #[inline]
    fn count_and_not(&self, rhs: &Self) -> u32 {
        self.words()
            .iter()
            .zip(rhs.words().iter())
            .map(|(&a, &b)| (a & !b).count_ones())
            .sum()
    }

    #[inline]
    fn count_and_not2(&self, rhs: &Self, not1: &Self) -> u32 {
        let aw = self.words();
        let rw = rhs.words();
        let nw = not1.words();
        let mut tot = 0u32;
        for i in 0..aw.len() {
            tot += (aw[i] & rw[i] & !nw[i]).count_ones();
        }
        tot
    }

    #[inline]
    fn assign_and_not(&mut self, lhs: &Self, rhs: &Self) {
        let dst = self.words_mut();
        let lw = lhs.words();
        let rw = rhs.words();
        for i in 0..dst.len() {
            dst[i] = lw[i] & !rw[i];
        }
    }

    #[inline]
    fn assign_or(&mut self, lhs: &Self, rhs: &Self) {
        let dst = self.words_mut();
        let lw = lhs.words();
        let rw = rhs.words();
        for i in 0..dst.len() {
            dst[i] = lw[i] | rw[i];
        }
    }

    #[inline]
    fn xor_intersects(&self, rhs: &Self, mask: &Self) -> bool {
        let aw = self.words();
        let rw = rhs.words();
        let mw = mask.words();
        for i in 0..aw.len() {
            if ((aw[i] ^ rw[i]) & mw[i]) != 0 {
                return true;
            }
        }
        false
    }

    #[inline]
    fn or_assign(&mut self, rhs: &Self) {
        for (a, &b) in self.words_mut().iter_mut().zip(rhs.words().iter()) {
            *a |= b;
        }
    }

    #[inline]
    fn and_assign(&mut self, rhs: &Self) {
        for (a, &b) in self.words_mut().iter_mut().zip(rhs.words().iter()) {
            *a &= b;
        }
    }

    #[inline]
    fn and_not_assign(&mut self, rhs: &Self) {
        for (a, &b) in self.words_mut().iter_mut().zip(rhs.words().iter()) {
            *a &= !b;
        }
    }

    /// `self |= src & !(avoid1 | avoid2)` with zero temporary allocations.
    #[inline]
    fn or_and_not2(&mut self, src: &Self, avoid1: &Self, avoid2: &Self) {
        let dst = self.words_mut();
        let sw = src.words();
        let a1 = avoid1.words();
        let a2 = avoid2.words();
        for i in 0..dst.len() {
            dst[i] |= sw[i] & !(a1[i] | a2[i]);
        }
    }

    /// Returns `self & !(avoid1 | avoid2)` into `out` without allocating.
    #[inline]
    fn assign_and_not2(&mut self, src: &Self, avoid1: &Self, avoid2: &Self) {
        let dst = self.words_mut();
        let sw = src.words();
        let a1 = avoid1.words();
        let a2 = avoid2.words();
        for i in 0..dst.len() {
            dst[i] = sw[i] & !(a1[i] | a2[i]);
        }
    }

    /// Computes `out = (raw & !done) & !(skip | oneway) [& allowed]` without heap alloc.
    #[inline]
    fn assign_collect_rem(
        &mut self,
        raw: &Self,
        done: &Self,
        skip: &Self,
        oneway: &Self,
        allowed: Option<&Self>,
    ) {
        let dst = self.words_mut();
        let rw = raw.words();
        let dw = done.words();
        let sw = skip.words();
        let ow = oneway.words();
        match allowed {
            Some(aw_bs) => {
                let aw = aw_bs.words();
                for i in 0..dst.len() {
                    dst[i] = rw[i] & !dw[i] & !(sw[i] | ow[i]) & aw[i];
                }
            }
            None => {
                for i in 0..dst.len() {
                    dst[i] = rw[i] & !dw[i] & !(sw[i] | ow[i]);
                }
            }
        }
    }

    /// Computes `out = rem & mask` without heap allocation.
    #[inline]
    fn assign_and(&mut self, lhs: &Self, rhs: &Self) {
        let dst = self.words_mut();
        let lw = lhs.words();
        let rw = rhs.words();
        for i in 0..dst.len() {
            dst[i] = lw[i] & rw[i];
        }
    }

    /// Computes `out = rem & (m1 | m2)` without heap allocation.
    #[inline]
    fn assign_and_or2(&mut self, lhs: &Self, m1: &Self, m2: &Self) {
        let dst = self.words_mut();
        let lw = lhs.words();
        let w1 = m1.words();
        let w2 = m2.words();
        for i in 0..dst.len() {
            dst[i] = lw[i] & (w1[i] | w2[i]);
        }
    }

    #[inline]
    fn intersects(&self, rhs: &Self) -> bool {
        self.words()
            .iter()
            .zip(rhs.words().iter())
            .any(|(&a, &b)| (a & b) != 0)
    }

    /// Returns `(self & !rhs) != 0`.
    #[inline]
    fn intersects_not(&self, rhs: &Self) -> bool {
        self.words()
            .iter()
            .zip(rhs.words().iter())
            .any(|(&a, &b)| (a & !b) != 0)
    }

    /// Returns `(self & req) == req`.
    #[inline]
    fn contains_all(&self, req: &Self) -> bool {
        self.words()
            .iter()
            .zip(req.words().iter())
            .all(|(&a, &b)| (a & b) == b)
    }

    /// Pops and returns the lowest set bit index (matching Python `x & -x`), or `None`.
    #[inline]
    fn pop_lsb(&mut self) -> Option<usize> {
        for (wi, w) in self.words_mut().iter_mut().enumerate() {
            if *w != 0 {
                let tz = w.trailing_zeros() as usize;
                *w &= *w - 1;
                return Some((wi << 6) + tz);
            }
        }
        None
    }
}

#[inline]
fn decode_le_bytes_into(bytes: &[u8], dst: &mut [u64]) {
    dst.fill(0);
    let full = bytes.len() / 8;
    let copy_words = full.min(dst.len());
    for i in 0..copy_words {
        let base = i * 8;
        let chunk: [u8; 8] = bytes[base..base + 8].try_into().unwrap();
        dst[i] = u64::from_le_bytes(chunk);
    }
    if full < dst.len() {
        let rem = &bytes[full * 8..];
        if !rem.is_empty() {
            let mut tail = [0u8; 8];
            tail[..rem.len()].copy_from_slice(rem);
            dst[full] = u64::from_le_bytes(tail);
        }
    }
}

#[inline]
fn encode_le_bytes(words: &[u64], out_bytes: usize) -> Vec<u8> {
    let mut out = vec![0u8; out_bytes];
    let full = out_bytes / 8;
    let copy_words = full.min(words.len());
    for i in 0..copy_words {
        let le = words[i].to_le_bytes();
        let base = i * 8;
        out[base..base + 8].copy_from_slice(&le);
    }
    let rem_len = out_bytes.saturating_sub(copy_words * 8);
    if rem_len > 0 && copy_words < words.len() {
        let le = words[copy_words].to_le_bytes();
        let copy_n = rem_len.min(8);
        let base = copy_words * 8;
        out[base..base + copy_n].copy_from_slice(&le[..copy_n]);
    }
    out
}

/// Zero-heap stack-allocated bitset parameterized by 64-bit word count `N`.
#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]
pub struct FixedBits<const N: usize>(pub [u64; N]);

impl<const N: usize> BitSet for FixedBits<N> {
    #[inline]
    fn zero(_words: usize) -> Self {
        Self([0u64; N])
    }

    #[inline]
    fn zero_like(&self) -> Self {
        Self([0u64; N])
    }

    fn from_le_bytes(bytes: &[u8], _words: usize) -> Self {
        let mut arr = [0u64; N];
        decode_le_bytes_into(bytes, &mut arr);
        Self(arr)
    }

    fn to_le_bytes(&self, out_bytes: usize) -> Vec<u8> {
        encode_le_bytes(&self.0, out_bytes)
    }

    #[inline]
    fn words(&self) -> &[u64] {
        &self.0
    }

    #[inline]
    fn words_mut(&mut self) -> &mut [u64] {
        &mut self.0
    }
}

/// Heap-backed fallback bitset for huge towers exceeding 2048 events/groups.
#[derive(Clone, PartialEq, Eq, Hash, Debug)]
pub struct DynBits(pub Box<[u64]>);

impl BitSet for DynBits {
    fn zero(words: usize) -> Self {
        Self(vec![0u64; words].into_boxed_slice())
    }

    fn zero_like(&self) -> Self {
        Self(vec![0u64; self.0.len()].into_boxed_slice())
    }

    fn from_le_bytes(bytes: &[u8], words: usize) -> Self {
        let mut buf = vec![0u64; words];
        decode_le_bytes_into(bytes, &mut buf);
        Self(buf.into_boxed_slice())
    }

    fn to_le_bytes(&self, out_bytes: usize) -> Vec<u8> {
        encode_le_bytes(&self.0, out_bytes)
    }

    #[inline]
    fn words(&self) -> &[u64] {
        &self.0
    }

    #[inline]
    fn words_mut(&mut self) -> &mut [u64] {
        &mut self.0
    }
}
