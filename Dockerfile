FROM apify/actor-python-playwright:3.13
COPY requirements.txt ./
RUN pip install -r requirements.txt
COPY . ./
CMD ["python3", "main.py"]
