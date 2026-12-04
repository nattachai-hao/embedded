import io, os
import tensorflow as tf
import numpy as np
import sys

import ei_tensorflow.training
from ei_tensorflow.filter_outputs import output_redirector, print_filtered_output

def run_converter(converter: tf.lite.TFLiteConverter, redirect_streams=True):
    # The converter outputs some garbage that we don't want to end up in the user's log,
    # so we have to catch the c stdout/stderr and filter the things we don't want to keep.
    # TODO: Wrap this up more elegantly in a single 'with'

    # on macOS the functions below reference some kernel functions that can't be overriden
    # so just invoke the converter
    if (sys.platform == 'darwin' or not redirect_streams):
        return converter.convert()

    output_out = io.StringIO()
    output_err = io.StringIO()
    converted_model = None
    conversion_error = None
    with output_redirector('stdout', output_out), output_redirector('stderr', output_err):
        try:
            converted_model = converter.convert()
        except Exception as e:
            conversion_error = e
    print_filtered_output(output_out)
    print_filtered_output(output_err)
    if (conversion_error):
        raise conversion_error
    return converted_model

def convert_float32(concrete_func, keras_model, dir_path, filename):
    try:
        print('Converting TensorFlow Lite float32 model...', flush=True)
        converter = tf.lite.TFLiteConverter.from_concrete_functions([concrete_func], keras_model)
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
        with open(os.path.join(dir_path, filename), 'wb') as f:
            f.write(tflite_model)
        return tflite_model
    except Exception as err:
        print('Unable to convert and save TensorFlow Lite float32 model:')
        print(err)

# Declare a generator that can feed the TensorFlow Lite converter during quantization
def representative_dataset_generator(validation_dataset):
    def gen():
        for data, _ in validation_dataset.take(-1):
            yield [tf.convert_to_tensor([data])]
    return gen

def convert_int8_io_int8(concrete_func, keras_model, dataset_generator,
                         dir_path, filename, disable_per_channel = False):
    try:
        print('Converting TensorFlow Lite int8 quantized model...', flush=True)
        converter = tf.lite.TFLiteConverter.from_concrete_functions([concrete_func], keras_model)
        if disable_per_channel:
            converter._experimental_disable_per_channel = disable_per_channel
            print('Note: Per channel quantization has been automatically disabled for this model. '
                  'You can configure this in Keras (expert) mode.')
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
        with open(os.path.join(dir_path, filename), 'wb') as f:
            f.write(tflite_quant_model)
        return tflite_quant_model
    except Exception as err:
        print('Unable to convert and save TensorFlow Lite int8 quantized model:')
        print(err)

def convert_to_tf_lite(model, best_model_path, dir_path, saved_model_dir, h5_model_path,
                      validation_dataset, model_input_shape, model_filenames_float,
                      model_filenames_quantised_int8, disable_per_channel = False, syntiant_target=False,
                      akida_model=False, skip_int8=False):
    model = ei_tensorflow.training.save_model(model, best_model_path, dir_path,
                                              saved_model_dir, h5_model_path, syntiant_target,
                                              akida_model=akida_model)
    dataset_generator = representative_dataset_generator(validation_dataset)
    concrete_func = ei_tensorflow.training.get_concrete_function(model, model_input_shape)

    tflite_model = convert_float32(concrete_func, model, dir_path, model_filenames_float)
    if not skip_int8:
        tflite_quant_model = convert_int8_io_int8(concrete_func, model, dataset_generator,
                                                dir_path, model_filenames_quantised_int8,
                                                disable_per_channel)
    else:
        tflite_quant_model = None

    return model, tflite_model, tflite_quant_model

def convert_jax_to_tflite_float32(jax_function, input_shape, redirect_streams=True):
    """
    Converts a JAX function into a tflite model and returns it.
    """
    input_shape = (1, *input_shape)
    converter = tf.lite.TFLiteConverter.experimental_from_jax(
        [jax_function],
        [[('', np.zeros(input_shape))]])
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
    tflite_model = run_converter(converter, redirect_streams)
    return tflite_model

def convert_jax_to_tflite_int8(jax_function, input_shape, dataset_generator, redirect_streams=True):
    """
    Converts a JAX function into a tflite model and returns it.
    """
    input_shape = (1, *input_shape)
    converter = tf.lite.TFLiteConverter.experimental_from_jax(
        [jax_function],
        [[('', np.zeros(input_shape))]])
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
    tflite_model = run_converter(converter, redirect_streams)
    return tflite_model
