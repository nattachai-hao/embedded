#!/bin/bash
set -o pipefail

# The first argument is the name of the venv
VENV_NAME=$1
# The remainder are passed to the python executable
ARGS=${@:2}

UNAME=`uname -m`
FILTER="All log messages before absl|tf_tfl_flatbuffer_helpers.cc|MLIR V1 optimization pass is not enabled|Attempting to register factory|computation placer already registered|Unable to register cuDNN factory|Unable to register cuBLAS factory"

if [ "$UNAME" == "aarch64" ]; then
    # For M1, preload libgomp to avoid this bug https://stackoverflow.com/questions/67735216/after-using-pip-i-get-the-error-scikit-learn-has-not-been-built-correctly
    LD_PRELOAD="libgomp.so.1 /app/keras/.venv/lib/python3.10/site-packages/scikit_learn.libs/libgomp-d22c30c5.so.1.0.0 /app/keras/.venv/lib/python3.10/site-packages/akida.libs/libgomp-947d5fa1.so.1.0.0" \
        /app/$VENV_NAME/.venv/bin/python3 -u $ARGS 2>&1 | grep -vE "$FILTER"
    PY_STATUS=${PIPESTATUS[0]}
else
    # Run using python executable from the provided venv
    /app/$VENV_NAME/.venv/bin/python3 -u $ARGS 2>&1 | grep -vE "$FILTER"
    PY_STATUS=${PIPESTATUS[0]}
fi

if [ "$PY_STATUS" -ne 0 ]; then
    # Python failed -> propagate that
    exit "$PY_STATUS"
fi
