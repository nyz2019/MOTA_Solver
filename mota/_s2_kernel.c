#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#if defined(_MSC_VER)
#include <intrin.h>
static inline int ctz64(uint64_t x) {
    unsigned long idx;
    _BitScanForward64(&idx, x);
    return (int)idx;
}
#else
static inline int ctz64(uint64_t x) {
    return __builtin_ctzll(x);
}
#endif

/*
 * Optional C99 bitmask-graph hot-path kernel for S2 spatial solver.
 * Exact bit-for-bit parity with TowerAnalysis._fill_from_blocked and
 * StaticTowerIR.state_contacts safe-component flood-fill.
 */

#define STACK_WORDS 32

static int pylong_to_words(PyObject *obj, uint64_t *dst, Py_ssize_t n_words) {
    size_t n_bytes = (size_t)n_words * sizeof(uint64_t);
    memset(dst, 0, n_bytes);
    if (!PyLong_Check(obj)) {
        PyErr_SetString(PyExc_TypeError, "bitmask must be int");
        return -1;
    }
#if PY_VERSION_HEX >= 0x030D0000
    Py_ssize_t rc = PyLong_AsNativeBytes(
        obj, dst, (Py_ssize_t)n_bytes,
        Py_ASNATIVEBYTES_LITTLE_ENDIAN | Py_ASNATIVEBYTES_UNSIGNED_BUFFER
    );
    if (rc < 0) {
        return -1;
    }
    return 0;
#else
    if (_PyLong_AsByteArray((PyLongObject *)obj, (unsigned char *)dst, n_bytes, 1, 0) < 0) {
        /* If mask has bits beyond n_words*64, truncate safely by shifting or mask?
           In practice n_words covers all valid group/event indices. */
        return -1;
    }
    return 0;
#endif
}

static PyObject *words_to_pylong(const uint64_t *src, Py_ssize_t n_words) {
    /* Trim trailing zero words so small bitmasks convert even faster. */
    while (n_words > 0 && src[n_words - 1] == 0) {
        n_words--;
    }
    if (n_words == 0) {
        return PyLong_FromLong(0);
    }
    size_t n_bytes = (size_t)n_words * sizeof(uint64_t);
#if PY_VERSION_HEX >= 0x030D0000
    return PyLong_FromUnsignedNativeBytes(src, n_bytes, Py_ASNATIVEBYTES_LITTLE_ENDIAN);
#else
    return _PyLong_FromByteArray((const unsigned char *)src, n_bytes, 1, 0);
#endif
}

typedef struct {
    PyObject_HEAD
    Py_ssize_t n_groups;
    Py_ssize_t g_words;
    Py_ssize_t e_words;
    uint64_t *edges;      /* n_groups * g_words */
    uint64_t *g_contacts; /* n_groups * e_words */
} S2GraphKernelObject;

static void S2GraphKernel_dealloc(S2GraphKernelObject *self) {
    free(self->edges);
    free(self->g_contacts);
    self->edges = NULL;
    self->g_contacts = NULL;
    Py_TYPE(self)->tp_free((PyObject *)self);
}

static int S2GraphKernel_init(S2GraphKernelObject *self, PyObject *args, PyObject *kwds) {
    PyObject *edges_obj = NULL;
    PyObject *contacts_obj = NULL;
    Py_ssize_t n_events = 0;
    if (!PyArg_ParseTuple(args, "OOn", &edges_obj, &contacts_obj, &n_events)) {
        return -1;
    }
    PyObject *edges_seq = PySequence_Fast(edges_obj, "edges must be a sequence");
    if (!edges_seq) {
        return -1;
    }
    PyObject *contacts_seq = PySequence_Fast(contacts_obj, "g_contacts must be a sequence");
    if (!contacts_seq) {
        Py_DECREF(edges_seq);
        return -1;
    }

    Py_ssize_t n_groups = PySequence_Fast_GET_SIZE(edges_seq);
    if (PySequence_Fast_GET_SIZE(contacts_seq) != n_groups || n_groups <= 0 || n_events < 0) {
        Py_DECREF(edges_seq);
        Py_DECREF(contacts_seq);
        PyErr_SetString(PyExc_ValueError, "invalid n_groups or n_events");
        return -1;
    }

    Py_ssize_t g_words = (n_groups + 63) / 64;
    Py_ssize_t e_words = (n_events > 0) ? ((n_events + 63) / 64) : 1;

    uint64_t *edges_buf = (uint64_t *)calloc((size_t)n_groups * (size_t)g_words, sizeof(uint64_t));
    uint64_t *contacts_buf = (uint64_t *)calloc((size_t)n_groups * (size_t)e_words, sizeof(uint64_t));
    if (!edges_buf || !contacts_buf) {
        free(edges_buf);
        free(contacts_buf);
        Py_DECREF(edges_seq);
        Py_DECREF(contacts_seq);
        PyErr_NoMemory();
        return -1;
    }

    PyObject **e_items = PySequence_Fast_ITEMS(edges_seq);
    PyObject **c_items = PySequence_Fast_ITEMS(contacts_seq);
    for (Py_ssize_t g = 0; g < n_groups; g++) {
        if (pylong_to_words(e_items[g], edges_buf + g * g_words, g_words) < 0 ||
            pylong_to_words(c_items[g], contacts_buf + g * e_words, e_words) < 0) {
            free(edges_buf);
            free(contacts_buf);
            Py_DECREF(edges_seq);
            Py_DECREF(contacts_seq);
            return -1;
        }
    }

    Py_DECREF(edges_seq);
    Py_DECREF(contacts_seq);

    free(self->edges);
    free(self->g_contacts);
    self->n_groups = n_groups;
    self->g_words = g_words;
    self->e_words = e_words;
    self->edges = edges_buf;
    self->g_contacts = contacts_buf;
    return 0;
}

static PyObject *S2GraphKernel_fill(S2GraphKernelObject *self, PyObject *args) {
    PyObject *blocked_obj = NULL;
    Py_ssize_t start_grp = 0;
    if (!PyArg_ParseTuple(args, "On", &blocked_obj, &start_grp)) {
        return NULL;
    }
    if (start_grp < 0 || start_grp >= self->n_groups) {
        PyErr_SetString(PyExc_IndexError, "start_grp out of range");
        return NULL;
    }

    Py_ssize_t gw = self->g_words;
    Py_ssize_t ew = self->e_words;

    uint64_t blk_stack[STACK_WORDS];
    uint64_t vis_stack[STACK_WORDS];
    uint64_t fr_stack[STACK_WORDS];
    uint64_t rc_stack[STACK_WORDS];

    uint64_t *blk = (gw <= STACK_WORDS) ? blk_stack : (uint64_t *)calloc((size_t)gw, sizeof(uint64_t));
    uint64_t *vis = (gw <= STACK_WORDS) ? vis_stack : (uint64_t *)calloc((size_t)gw, sizeof(uint64_t));
    uint64_t *fr  = (gw <= STACK_WORDS) ? fr_stack  : (uint64_t *)calloc((size_t)gw, sizeof(uint64_t));
    uint64_t *rc  = (ew <= STACK_WORDS) ? rc_stack  : (uint64_t *)calloc((size_t)ew, sizeof(uint64_t));
    if (!blk || !vis || !fr || !rc) {
        if (blk != blk_stack) free(blk);
        if (vis != vis_stack) free(vis);
        if (fr != fr_stack) free(fr);
        if (rc != rc_stack) free(rc);
        return PyErr_NoMemory();
    }

    if (pylong_to_words(blocked_obj, blk, gw) < 0) {
        if (blk != blk_stack) free(blk);
        if (vis != vis_stack) free(vis);
        if (fr != fr_stack) free(fr);
        if (rc != rc_stack) free(rc);
        return NULL;
    }

    memset(vis, 0, (size_t)gw * sizeof(uint64_t));
    memset(fr, 0, (size_t)gw * sizeof(uint64_t));
    memset(rc, 0, (size_t)ew * sizeof(uint64_t));

    fr[start_grp >> 6] = (uint64_t)1ULL << (start_grp & 63);

    const uint64_t *edges = self->edges;
    const uint64_t *g_contacts = self->g_contacts;

    for (;;) {
        int any = 0;
        for (Py_ssize_t w = 0; w < gw; w++) {
            uint64_t fw = fr[w];
            if (!fw) continue;
            any = 1;
            fr[w] = 0;
            vis[w] |= fw;
            while (fw) {
                int bit = ctz64(fw);
                fw &= (fw - 1);
                Py_ssize_t grp = (w << 6) + bit;
                const uint64_t *eg = edges + grp * gw;
                for (Py_ssize_t k = 0; k < gw; k++) {
                    fr[k] |= eg[k] & ~(blk[k] | vis[k]);
                }
                const uint64_t *cg = g_contacts + grp * ew;
                for (Py_ssize_t k = 0; k < ew; k++) {
                    rc[k] |= cg[k];
                }
            }
        }
        if (!any) break;
    }

    PyObject *vis_py = words_to_pylong(vis, gw);
    PyObject *rc_py = words_to_pylong(rc, ew);

    if (blk != blk_stack) free(blk);
    if (vis != vis_stack) free(vis);
    if (fr != fr_stack) free(fr);
    if (rc != rc_stack) free(rc);

    if (!vis_py || !rc_py) {
        Py_XDECREF(vis_py);
        Py_XDECREF(rc_py);
        return NULL;
    }
    PyObject *res = PyTuple_New(2);
    if (!res) {
        Py_DECREF(vis_py);
        Py_DECREF(rc_py);
        return NULL;
    }
    PyTuple_SET_ITEM(res, 0, vis_py);
    PyTuple_SET_ITEM(res, 1, rc_py);
    return res;
}

static PyObject *S2GraphKernel_fill_only(S2GraphKernelObject *self, PyObject *args) {
    PyObject *stop_obj = NULL;
    Py_ssize_t start_grp = 0;
    if (!PyArg_ParseTuple(args, "On", &stop_obj, &start_grp)) {
        return NULL;
    }
    if (start_grp < 0 || start_grp >= self->n_groups) {
        PyErr_SetString(PyExc_IndexError, "start_grp out of range");
        return NULL;
    }

    Py_ssize_t gw = self->g_words;
    uint64_t blk_stack[STACK_WORDS];
    uint64_t vis_stack[STACK_WORDS];
    uint64_t fr_stack[STACK_WORDS];

    uint64_t *blk = (gw <= STACK_WORDS) ? blk_stack : (uint64_t *)calloc((size_t)gw, sizeof(uint64_t));
    uint64_t *vis = (gw <= STACK_WORDS) ? vis_stack : (uint64_t *)calloc((size_t)gw, sizeof(uint64_t));
    uint64_t *fr  = (gw <= STACK_WORDS) ? fr_stack  : (uint64_t *)calloc((size_t)gw, sizeof(uint64_t));
    if (!blk || !vis || !fr) {
        if (blk != blk_stack) free(blk);
        if (vis != vis_stack) free(vis);
        if (fr != fr_stack) free(fr);
        return PyErr_NoMemory();
    }

    if (pylong_to_words(stop_obj, blk, gw) < 0) {
        if (blk != blk_stack) free(blk);
        if (vis != vis_stack) free(vis);
        if (fr != fr_stack) free(fr);
        return NULL;
    }

    memset(vis, 0, (size_t)gw * sizeof(uint64_t));
    memset(fr, 0, (size_t)gw * sizeof(uint64_t));
    fr[start_grp >> 6] = (uint64_t)1ULL << (start_grp & 63);

    const uint64_t *edges = self->edges;
    for (;;) {
        int any = 0;
        for (Py_ssize_t w = 0; w < gw; w++) {
            uint64_t fw = fr[w];
            if (!fw) continue;
            any = 1;
            fr[w] = 0;
            vis[w] |= fw;
            while (fw) {
                int bit = ctz64(fw);
                fw &= (fw - 1);
                Py_ssize_t grp = (w << 6) + bit;
                const uint64_t *eg = edges + grp * gw;
                for (Py_ssize_t k = 0; k < gw; k++) {
                    fr[k] |= eg[k] & ~(blk[k] | vis[k]);
                }
            }
        }
        if (!any) break;
    }

    PyObject *vis_py = words_to_pylong(vis, gw);
    if (blk != blk_stack) free(blk);
    if (vis != vis_stack) free(vis);
    if (fr != fr_stack) free(fr);
    return vis_py;
}

static PyMethodDef S2GraphKernel_methods[] = {
    {"fill", (PyCFunction)S2GraphKernel_fill, METH_VARARGS,
     "fill(blocked, start_grp) -> (visited, raw_contacts)"},
    {"fill_only", (PyCFunction)S2GraphKernel_fill_only, METH_VARARGS,
     "fill_only(stop_mask, start_grp) -> visited"},
    {NULL, NULL, 0, NULL}
};

static PyTypeObject S2GraphKernelType = {
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name = "_s2_kernel.S2GraphKernel",
    .tp_basicsize = sizeof(S2GraphKernelObject),
    .tp_itemsize = 0,
    .tp_dealloc = (destructor)S2GraphKernel_dealloc,
    .tp_flags = Py_TPFLAGS_DEFAULT,
    .tp_doc = "Flattened C99 bitmask-graph BFS kernel for S2 spatial solver",
    .tp_methods = S2GraphKernel_methods,
    .tp_init = (initproc)S2GraphKernel_init,
    .tp_new = PyType_GenericNew,
};

static PyModuleDef s2_kernel_module = {
    PyModuleDef_HEAD_INIT,
    "_s2_kernel",
    "Optional C99 hot-path kernel for S2 spatial solver",
    -1,
    NULL
};

PyMODINIT_FUNC PyInit__s2_kernel(void) {
    if (PyType_Ready(&S2GraphKernelType) < 0) {
        return NULL;
    }
    PyObject *m = PyModule_Create(&s2_kernel_module);
    if (!m) {
        return NULL;
    }
    Py_INCREF(&S2GraphKernelType);
    if (PyModule_AddObject(m, "S2GraphKernel", (PyObject *)&S2GraphKernelType) < 0) {
        Py_DECREF(&S2GraphKernelType);
        Py_DECREF(m);
        return NULL;
    }
    return m;
}
