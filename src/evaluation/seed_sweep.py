# run from the repo root: python src/evaluation/seed_sweep.py
import os
os.environ['CUDA_VISIBLE_DEVICES'] = '-1'
os.environ['TF_CPP_MIN_LOG_LEVEL'] = '3'
os.environ['TF_ENABLE_ONEDNN_OPTS'] = '0'

import multiprocessing as mp
import numpy as np
import pandas as pd
from pathlib import Path
from sklearn.preprocessing import StandardScaler
from sklearn.metrics import f1_score, confusion_matrix
from tensorflow.keras.layers import (Input, Dense, BatchNormalization, Activation, LSTM,
                                     RepeatVector, TimeDistributed)
from tensorflow.keras.models import Model, Sequential
from tensorflow.keras.optimizers import Adam
from tensorflow.keras.callbacks import EarlyStopping, ReduceLROnPlateau
import tensorflow as tf

data_dir = Path('data/raw/SKAB/data')
out_path = Path('results/metrics/seed_sweep.csv')

feature_cols = ['Accelerometer1RMS', 'Accelerometer2RMS', 'Current', 'Pressure',
                'Temperature', 'Thermocouple', 'Voltage', 'Volume Flow RateRMS']

SEEDS = range(5)
WORKERS = 3
TRAIN_SIZE = 400
Q = 0.99

# notebook 03
def autoencoder(X_train, X_test):
    inp = Input(shape=(8,))
    x = inp
    for units in [5, 4]:
        x = Activation('relu')(BatchNormalization()(Dense(units)(x)))
    x = Dense(2, activation='linear')(x)
    for units in [4, 5]:
        x = Activation('relu')(BatchNormalization()(Dense(units)(x)))
    model = Model(inp, Dense(8, activation='linear')(x))
    model.compile(optimizer=Adam(0.005), loss='mae', metrics=['mse'])
    model.fit(X_train, X_train, validation_split=0.2, epochs=40, batch_size=32, verbose=0,
              shuffle=True, callbacks=[EarlyStopping(patience=3, verbose=0)])

    residuals_train = pd.DataFrame(np.abs(X_train - model.predict(X_train, verbose=0))).sum(axis=1)
    UCL = residuals_train.quantile(Q) * 5 / 2
    residuals_test = pd.DataFrame(np.abs(X_test - model.predict(X_test, verbose=0))).sum(axis=1)
    return (residuals_test > UCL).astype(int).values

# notebook 04
def split_sequences(sequences, n_steps):
    X, y = [], []
    for i in range(len(sequences) - n_steps):
        X.append(sequences[i:i+n_steps, :])
        y.append(sequences[i+n_steps, :])
    return np.array(X), np.array(y)

def vanilla_lstm(X_train, X_test, units, n_steps=5):
    X_tr, y_tr = split_sequences(X_train, n_steps)
    X_te, y_te = split_sequences(X_test, n_steps)
    model = Sequential([
        Input(shape=(n_steps, 8)),
        LSTM(units, activation='relu', return_sequences=True),
        LSTM(units, activation='relu'),
        Dense(8)
    ])
    model.compile(optimizer='adam', loss='mae', metrics=['mse'])
    model.fit(X_tr, y_tr, validation_split=0.2, epochs=25, batch_size=32, verbose=0, shuffle=False,
              callbacks=[EarlyStopping(patience=10, verbose=0),
                         ReduceLROnPlateau(factor=0.1, patience=5, min_lr=0.0001, verbose=0)])

    residuals_train = pd.DataFrame(np.abs(y_tr - model.predict(X_tr, verbose=0))).sum(axis=1)
    UCL = residuals_train.quantile(Q) * 5
    residuals_test = pd.DataFrame(np.abs(y_te - model.predict(X_te, verbose=0))).sum(axis=1)
    return (residuals_test > UCL).astype(int).values

# notebook 05
def create_sequences(values, n_steps):
    return np.stack([values[i:i+n_steps] for i in range(len(values) - n_steps + 1)])

def lstm_ae(X_train, X_test, units, n_steps=10):
    X_tr, X_te = create_sequences(X_train, n_steps), create_sequences(X_test, n_steps)
    inputs = Input(shape=(n_steps, 8))
    x = LSTM(units, activation='relu')(inputs)
    x = RepeatVector(n_steps)(x)
    x = LSTM(units, activation='relu', return_sequences=True)(x)
    model = Model(inputs, TimeDistributed(Dense(8))(x))
    model.compile(optimizer='adam', loss='mae', metrics=['mse'])
    model.fit(X_tr, X_tr, validation_split=0.1, epochs=100, batch_size=32, verbose=0, shuffle=False,
              callbacks=[EarlyStopping(patience=5, verbose=0)])

    residuals_train = np.sum(np.mean(np.abs(X_tr - model.predict(X_tr, verbose=0)), axis=1), axis=1)
    UCL = np.percentile(residuals_train, Q * 100) * 3 / 2
    residuals_test = np.sum(np.mean(np.abs(X_te - model.predict(X_te, verbose=0)), axis=1), axis=1)

    # flag if all samples in window are anomalous
    anomalous = residuals_test > UCL
    pred = np.zeros(len(X_test))
    for i in range(n_steps - 1, len(X_te) - n_steps + 1):
        pred[i] = np.all(anomalous[i - n_steps + 1:i])
    return pred

MODELS = {
    'autoencoder': autoencoder,
    'vanilla_lstm_100': lambda X_train, X_test: vanilla_lstm(X_train, X_test, 100),
    'vanilla_lstm_16': lambda X_train, X_test: vanilla_lstm(X_train, X_test, 16),
    'lstm_ae_100': lambda X_train, X_test: lstm_ae(X_train, X_test, 100),
    'lstm_ae_16': lambda X_train, X_test: lstm_ae(X_train, X_test, 16),
}

def run(args):
    name, seed = args
    y_true, y_pred = [], []
    for folder in ['valve1', 'valve2', 'other']:
        for f in sorted((data_dir / folder).glob('*.csv')):
            df = pd.read_csv(f, sep=';', parse_dates=['datetime'], index_col='datetime')
            X, y = df[feature_cols].values, df['anomaly'].values
            scaler = StandardScaler()
            X_train = scaler.fit_transform(X[:TRAIN_SIZE])
            X_test = scaler.transform(X[TRAIN_SIZE:])

            tf.keras.utils.set_random_seed(seed)
            pred = MODELS[name](X_train, X_test)
            y_true.extend(y[-len(pred):])
            y_pred.extend(pred)

    tn, fp, fn, tp = confusion_matrix(y_true, y_pred).ravel()
    return name, seed, f1_score(y_true, y_pred), fp / (fp + tn) * 100, fn / (fn + tp) * 100

if __name__ == '__main__':
    if not out_path.exists():
        out_path.write_text('model,seed,f1,far,mar\n')
    saved = pd.read_csv(out_path)
    done = set(zip(saved['model'], saved['seed']))
    runs = [(name, seed) for name in MODELS for seed in SEEDS if (name, seed) not in done]

    # new process per run, tensorflow does not release memory
    with mp.get_context('spawn').Pool(WORKERS, maxtasksperchild=1) as pool:
        for row in pool.imap_unordered(run, runs):
            with open(out_path, 'a') as f:
                f.write(','.join(map(str, row)) + '\n')
            print(*row, flush=True)
    pd.read_csv(out_path).sort_values(['model', 'seed']).to_csv(out_path, index=False)
