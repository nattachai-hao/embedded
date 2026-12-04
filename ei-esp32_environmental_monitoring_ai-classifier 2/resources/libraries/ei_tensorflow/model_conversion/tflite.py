import tensorflow as tf
from ..conversion import run_converter

def convert_int8_io_int8(tf_model_path, dataset_generator,
                                         tflite_file, disable_per_channel = False):
    converter = tf.lite.TFLiteConverter.from_saved_model(tf_model_path)
    if disable_per_channel:
        converter._experimental_disable_per_channel = disable_per_channel
        print('    Note: Per channel quantization has been automatically disabled for this model.')
    converter.optimizations = [tf.lite.Optimize.DEFAULT]
    converter.representative_dataset = dataset_generator
    # Force the input and output to be int8
    converter.target_spec.supported_ops = [tf.lite.OpsSet.TFLITE_BUILTINS_INT8]
    # Restrict the supported types to avoid ops that are not TFLM compatible
    converter.target_spec.supported_types = [tf.dtypes.int8]
    converter.inference_input_type = tf.int8
    converter.inference_output_type = tf.int8
    # Quantization for FullyConnected layer is switched from per-tensor to per-channel scales for
    # dynamic range quantization use case. Disable this to ensure we have the exact same quantization
    # between TF2.11 and TF2.19
    converter._experimental_disable_per_channel_quantization_for_dense_layers = True
    tflite_quant_model = run_converter(converter)
    with open(tflite_file, 'wb') as f:
        f.write(tflite_quant_model)
    return tflite_quant_model

def convert_float32(tf_model_path, tflite_file):
    converter = tf.lite.TFLiteConverter.from_saved_model(tf_model_path)
    converter.target_spec.supported_ops = [
        tf.lite.OpsSet.TFLITE_BUILTINS, # enable TensorFlow Lite ops.
        tf.lite.OpsSet.SELECT_TF_OPS # enable TensorFlow ops.
    ]
    # Restrict the supported types to avoid ops that are not TFLM compatible
    converter.target_spec.supported_types = [
        tf.dtypes.float32,
        tf.dtypes.int8
    ]
    # Quantization for FullyConnected layer is switched from per-tensor to per-channel scales for
    # dynamic range quantization use case. Disable this to ensure we have the exact same quantization
    # between TF2.11 and TF2.19
    converter._experimental_disable_per_channel_quantization_for_dense_layers = True
    tflite_model = run_converter(converter)
    with open(tflite_file, 'wb') as f:
        f.write(tflite_model)
    return tflite_model
