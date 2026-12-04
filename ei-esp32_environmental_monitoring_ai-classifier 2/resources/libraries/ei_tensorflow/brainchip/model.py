import os
import tensorflow as tf
import akida
from cnn2snn import convert

def get_akida_converted_model(model, input_shape):
    # https://doc.brainchipinc.com/api_reference/cnn2snn_apis.html#convert
    # The input_scaling param works like this:
    # input_akida = input_scaling[0] * input_keras + input_scaling[1]
    # It needs to be matched by a similar conversion when we perform inference.
    input_scaling = None
    if len(input_shape) == 3:
        # Don't set input scaling explicitly if there is a rescaling layer present
        # TODO: Make an explicit function for doing these layer checks
        rescaling = [layer for layer in model.layers if isinstance(layer, tf.keras.layers.Rescaling)]
        if len(rescaling) == 0:
            input_scaling = (255, 0)

    return convert(model, input_scaling=input_scaling)

def convert_akida_model(dir_path, model, model_path, input_shape):
    if not isinstance(model, (akida.Model)):
        print('Converting to Akida model...')
        print('')
        model_akida = get_akida_converted_model(model, input_shape)
        print('Converting to Akida model OK')
        print('')
    else:
        print('Requested model is already converted to Akida')
        model_akida = model

    # try to map the model on the virtual AKD1000 device
    model_akida.map(akida.AKD1000())

    model_akida.summary()

    print('Saving Akida model...')
    model_akida.save(os.path.join(dir_path, model_path))
    print('Saving Akida model OK')

def save_akida_model(akida_model, path):
    print('Saving Akida model...', flush=True)
    to_save = tf.keras.models.clone_model(akida_model)
    to_save.save(path)
    print('Saving Akida model OK', flush=True)

def load_akida_model(path):
    return akida.Model(path)
