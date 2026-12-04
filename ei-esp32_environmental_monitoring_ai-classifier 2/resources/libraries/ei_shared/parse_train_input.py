from __future__ import annotations
from typing import Literal, NamedTuple, Optional, Any
from types import SimpleNamespace
import json
import numpy as np

class TrainInput(NamedTuple):
    classes: list[str]
    mode: Literal['classification', 'regression', 'object-detection']
    printHWInfo: Optional[bool]
    inputShape: tuple[int]
    inputShapeString: str
    yType: Literal['npy', 'structured']
    trainTestSplit: float
    stratifiedTrainTest: bool
    onlineDspConfig: Optional[Any]
    convertInt8: bool
    objectDetectionLastLayer: Optional[Literal['mobilenet-ssd', 'fomo', 'yolov5', 'yolov5v5-drpai', 'yolox', 'yolov7']]
    objectDetectionAugmentation: Optional[bool]
    # Batch size is provided here when training SSD object detection models,
    # but not used for other models.
    objectDetectionBatchSize: Optional[int]
    syntiantTarget: Optional[bool]
    maxTrainingTimeSeconds: int
    remainingGpuComputeTimeSeconds: int
    isEnterpriseProject: bool

def parse_train_input(file: str) -> TrainInput:
    with open(file, 'r') as f:
        # the object_hook here makes proper keys of every property, so rather than:
        # x['mode'], you can type x.mode, like a normal well-behaved person
        x = json.loads(f.read(), object_hook=lambda d: SimpleNamespace(**d))
        return x

def parse_input_shape(s: str) -> tuple[int, ...]:
    # the inputShapeString comes in as the string "(33,3,)" - so turn it into a proper tuple (33,3)
    input_shape = tuple([ int(x) for x in list(filter(None, s.replace('(', '').replace(')', '').split(','))) ])
    return input_shape

def label_map_metadata_supports_multi_head(label_map_metadata):
    # Check the model config
    if not getattr(label_map_metadata, 'useMultiHeadInference', False):
        return False

    # Check that we have class info for all heads
    for pair in getattr(label_map_metadata, 'columns', []):
        if not hasattr(pair, 'classes') or pair.classes is None:
            return False
    return True

# Build a dataset per label-map key
def load_label_map_data_multi_head(y, class_map, label_map_metadata, mode):
    y_per_head = {}
    for col in getattr(label_map_metadata, 'columns', []):
        if mode == 'classification':
            # Each column is a { key, classes[] } pair.
            # Classes is the list of training classes for that key, in-order.
            # class_map is the in-order list of classes from feature generation, allowing us to map y
            # (which has per-key classes as 1-indexed labels) back to the actual label.
            # So now we can convert to a one-hot representation for this key:
            # NaN means that this sample has no annotation for this head. Do not use zero here:
            # an all-zero classification row cannot distinguish a missing target from label data.
            y_np = np.full(shape=(len(y), len(col.classes)), fill_value=np.nan)
            for ix in range(0, len(y)):
                class_ix = y[ix]['labelMapLabels'].get(col.key)
                if class_ix is None:
                    # This head is not part of the sample's ground truth and must not be scored.
                    continue
                # DSP is 1-indexed so subtract 1
                class_name = class_map[class_ix - 1]
                if class_name not in col.classes:
                    # E.g. when a class is in test but not train
                    continue
                one_hot_class_ix = col.classes.index(class_name)
                y_np[ix] = 0
                # Set to 1
                y_np[ix][one_hot_class_ix] = 1
            # Store against this key
            y_per_head[col.key] = y_np
        elif mode == 'regression':
            # NaN represents a missing annotation. A numeric zero is a valid regression target and
            # must remain distinguishable from a missing key.
            y_np = np.full(shape=(len(y), 1), fill_value=np.nan)
            for ix in range(0, len(y)):
                class_ix = y[ix]['labelMapLabels'].get(col.key)
                if class_ix is None:
                    # This head is not part of the sample's ground truth and must not be scored.
                    continue
                class_value = class_map[class_ix - 1]
                y_np[ix][0] = float(class_value)
            y_per_head[col.key] = y_np
        else:
            raise Exception(f'Unrecognized mode for multi-head dataset: "{mode}"')
    return y_per_head

def load_label_map_data(X, y, classes, label_map_metadata, mode, training_classes = None):
    # If dataset + model configured for multi-head: load a structured dataset
    if label_map_metadata_supports_multi_head(label_map_metadata):
        return load_label_map_data_multi_head(y, classes, label_map_metadata, mode)

    # Convert label map data (structured) to npy dataset
    # Classification: similar to one-hot, but multiple columns may be 1
    # as we allow multiple classes, e.g.:
    # { "type": "car", "color": "red" }, { "type": "van", "color": "red" } ->
    #   [ 1, 1, 0 ], [ 0, 1, 1 ] ( [ is_car, is_red, is_van ] )
    # Anomaly: same logic as classification; downstream blocks don't rely on
    # labels anyway.
    # Regression: in-order output vector, one column per attribute, e.g.
    # { "price": 1000, "rooms": 2 }, { "price": 500, "rooms": 1 } ->
    #   [ 1000, 2 ], [ 500, 1 ] ( [ price, rooms ] )
    if mode == 'classification' or mode == 'anomaly':
        # Create |X| x |classes| set of zeroes
        if training_classes is not None:
            y_np = np.zeros(shape=(len(X), len(training_classes)))
        else:
            y_np = np.zeros(shape=(len(X), len(classes)))
        # For each sample, set column to 1 for each present label
        for ix in range(0, len(y)):
            for class_ix in y[ix]['labelMapLabels'].values():
                if training_classes is not None:
                    # Map to the index from the training labels
                    class_name = classes[class_ix - 1]
                    if not class_name in training_classes:
                        # Skip classes that appear in test but not in training
                        continue
                    class_ix = training_classes.index(class_name) + 1
                y_np[ix][class_ix - 1] = 1
        return y_np
    elif mode == 'regression':
        label_map_cols = [ c.key for c in label_map_metadata.columns ]
        # Create |X| x |cols| set of zeroes
        y_np = np.zeros(shape=(len(X), len(label_map_cols)))
        # For each sample, set values in appropriate columns
        for ix in range(0, len(y)):
            for key, value in y[ix]['labelMapLabels'].items():
                if key not in label_map_cols:
                    continue
                col_ix = label_map_cols.index(key)
                y_np[ix][col_ix] = float(classes[value - 1])
        return y_np

def parse_head_info(label_map_metadata):
    all_cols = {}
    for column in label_map_metadata.columns:
        if column.classes is None or len(column.classes) == 0:
            continue
        all_cols[column.key] = len(column.classes)
    return all_cols
