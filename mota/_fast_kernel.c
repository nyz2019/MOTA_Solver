#define PY_SSIZE_T_CLEAN
#include <Python.h>

/*
 * Optional C99 hot-path kernel for MOTA_Solver.
 * Exact bit-for-bit parity with StaticTowerIR.battle_loss for 7/8/9/10-tuple enemies
 * including special 7 (break_armor), 8 (counter_mode 1/2/3), and 9 (purge).
 *
 * diff_code: 0 = hard, 1 = normal, 2 = easy
 */

static PyObject *compute_enemy_loss_from_tuple(
    PyObject *enemy,
    long long attack,
    long long defense,
    long long eff_ward,
    int diff_code
) {
    if (!PyTuple_Check(enemy)) {
        PyErr_SetString(PyExc_TypeError, "enemy must be a tuple");
        return NULL;
    }
    Py_ssize_t n = PyTuple_GET_SIZE(enemy);
    if (n < 7) {
        PyErr_SetString(PyExc_ValueError, "enemy tuple must have at least 7 elements");
        return NULL;
    }

    long long hp = PyLong_AsLongLong(PyTuple_GET_ITEM(enemy, 0));
    long long enemy_attack = PyLong_AsLongLong(PyTuple_GET_ITEM(enemy, 1));
    long long enemy_defense = PyLong_AsLongLong(PyTuple_GET_ITEM(enemy, 2));
    long long first = PyLong_AsLongLong(PyTuple_GET_ITEM(enemy, 4));
    PyObject *magic_obj = PyTuple_GET_ITEM(enemy, 5);
    long long hits = PyLong_AsLongLong(PyTuple_GET_ITEM(enemy, 6));
    long long solid_gap = (n >= 8) ? PyLong_AsLongLong(PyTuple_GET_ITEM(enemy, 7)) : 0;
    if (PyErr_Occurred()) {
        if (PyErr_ExceptionMatches(PyExc_OverflowError)) {
            PyErr_Clear();
            Py_RETURN_NOTIMPLEMENTED;
        }
        return NULL;
    }
    const long long SAFE_CAP = (1LL << 45);
    if (hp > SAFE_CAP || enemy_attack > SAFE_CAP || enemy_defense > SAFE_CAP ||
        enemy_defense < -SAFE_CAP || first > SAFE_CAP || hits > SAFE_CAP ||
        solid_gap > SAFE_CAP || attack > SAFE_CAP || defense > SAFE_CAP ||
        defense < -SAFE_CAP || eff_ward > SAFE_CAP || eff_ward < -SAFE_CAP) {
        Py_RETURN_NOTIMPLEMENTED;
    }

    long long strike = attack - enemy_defense;
    if (strike <= 0) {
        Py_RETURN_NONE;
    }
    if (solid_gap > 0 && strike > solid_gap) {
        strike = solid_gap;
    }
    if (diff_code == 2) { /* easy */
        strike = (long long)((double)strike * 1.12);
        eff_ward = eff_ward + (eff_ward / 2);
    }

    long long def_eff;
    if (PyBool_Check(magic_obj)) {
        def_eff = (magic_obj == Py_True) ? 0 : defense;
    } else {
        double magic_ratio = PyFloat_AsDouble(magic_obj);
        if (PyErr_Occurred()) {
            return NULL;
        }
        def_eff = defense - (long long)((double)defense * magic_ratio);
    }

    long long break_dmg = 0;
    long long counter_flat = 0;
    long long counter_atk = 0;
    long long purge_dmg = 0;
    long long counter_mode = 0;

    if (n > 9) {
        PyObject *extra = PyTuple_GET_ITEM(enemy, 9);
        if (extra != Py_None && PyTuple_Check(extra) && PyTuple_GET_SIZE(extra) >= 4) {
            double break_armor = PyFloat_AsDouble(PyTuple_GET_ITEM(extra, 0));
            double counter_ratio = PyFloat_AsDouble(PyTuple_GET_ITEM(extra, 1));
            counter_mode = PyLong_AsLongLong(PyTuple_GET_ITEM(extra, 2));
            double purge_ratio = PyFloat_AsDouble(PyTuple_GET_ITEM(extra, 3));
            if (PyErr_Occurred()) {
                return NULL;
            }
            if (break_armor != 0.0) {
                break_dmg = (long long)((double)defense * break_armor);
            }
            if (counter_ratio != 0.0 && counter_mode == 2) {
                counter_atk = (long long)((double)attack * counter_ratio);
            } else if (counter_ratio != 0.0 && (counter_mode == 1 || counter_mode == 3)) {
                counter_flat = (long long)((double)attack * counter_ratio);
            }
            if (purge_ratio != 0.0 && eff_ward > 0) {
                purge_dmg = (long long)((double)eff_ward * purge_ratio);
            }
        }
    }

    long long retaliation = enemy_attack + counter_atk - def_eff;
    if (retaliation < 0) {
        retaliation = 0;
    }
    long long hero_turns = (hp - 1) / strike + 1;
    long long hits_taken = hero_turns - 1 + first;
    long long counter_turns = (counter_mode == 3) ? hero_turns : (hits_taken + 1);
    double flat_prod = counter_flat ? ((double)counter_flat * (double)counter_turns) : 0.0;
    double hit_prod = (double)hits_taken * (double)hits * (double)retaliation;
    if (flat_prod > 4.0e15 || flat_prod < -4.0e15 ||
        hit_prod > 4.0e15 || hit_prod < -4.0e15) {
        Py_RETURN_NOTIMPLEMENTED;
    }
    long long extra_dmg = break_dmg + purge_dmg + (counter_flat ? (counter_flat * counter_turns) : 0);
    long long loss = hits_taken * hits * retaliation + extra_dmg - eff_ward;
    if (loss < 0) {
        loss = 0;
    }
    if (diff_code == 1) { /* normal */
        loss = (long long)((double)loss * 0.96);
    } else if (diff_code == 2) { /* easy */
        loss = (long long)((double)loss * 0.90);
    }
    return PyLong_FromLongLong(loss);
}

static PyObject *py_battle_loss_tuple(PyObject *self, PyObject *args) {
    PyObject *enemy;
    long long attack, defense, eff_ward;
    int diff_code = 0;
    if (!PyArg_ParseTuple(args, "OLLL|i", &enemy, &attack, &defense, &eff_ward, &diff_code)) {
        return NULL;
    }
    return compute_enemy_loss_from_tuple(enemy, attack, defense, eff_ward, diff_code);
}

static PyObject *py_batch_battle_loss(PyObject *self, PyObject *args) {
    PyObject *enemies;
    long long attack, defense, eff_ward;
    int diff_code = 0;
    if (!PyArg_ParseTuple(args, "OLLL|i", &enemies, &attack, &defense, &eff_ward, &diff_code)) {
        return NULL;
    }
    PyObject *seq = PySequence_Fast(enemies, "enemies must be a sequence");
    if (!seq) {
        return NULL;
    }
    Py_ssize_t count = PySequence_Fast_GET_SIZE(seq);
    PyObject *result = PyList_New(count);
    if (!result) {
        Py_DECREF(seq);
        return NULL;
    }
    for (Py_ssize_t i = 0; i < count; i++) {
        PyObject *item = PySequence_Fast_GET_ITEM(seq, i);
        PyObject *val = compute_enemy_loss_from_tuple(item, attack, defense, eff_ward, diff_code);
        if (!val) {
            Py_DECREF(result);
            Py_DECREF(seq);
            return NULL;
        }
        PyList_SET_ITEM(result, i, val);
    }
    Py_DECREF(seq);
    return result;
}

static PyMethodDef FastKernelMethods[] = {
    {"battle_loss_tuple", py_battle_loss_tuple, METH_VARARGS,
     "Compute battle HP loss for a 7/8/9/10-tuple enemy in C."},
    {"batch_battle_loss", py_batch_battle_loss, METH_VARARGS,
     "Compute battle HP losses for a sequence of enemy tuples in C."},
    {NULL, NULL, 0, NULL}
};

static struct PyModuleDef fastkernelmodule = {
    PyModuleDef_HEAD_INIT,
    "_fast_kernel",
    "Optional C99 hot-path kernel for MOTA_Solver.",
    -1,
    FastKernelMethods
};

PyMODINIT_FUNC PyInit__fast_kernel(void) {
    return PyModule_Create(&fastkernelmodule);
}
