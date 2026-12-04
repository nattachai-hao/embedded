FROM public.ecr.aws/g7a8t7v6/jobs-container-keras-export-base:590fa5744695884b66fade268800d18f7f6c14c5

WORKDIR /scripts

ENV TF_USE_LEGACY_KERAS=True

# Install extra dependencies here
COPY requirements.txt ./
RUN /app/keras/.venv/bin/pip3 install --no-cache-dir -r requirements.txt

# Copy all files to the home directory
COPY . ./

# The train command (we run this from the keras venv, which has all dependencies)
ENTRYPOINT [ "./run-python-with-venv.sh", "keras", "train.py" ]
