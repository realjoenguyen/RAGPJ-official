To configure your environment for word embedding tasks using the Instructor Embedding project in your specified directory, you can run the following sequence of commands in your terminal. This adapts the setup process from the provided Colab notebook to a standard Linux environment.
### 1. Clone the Repository
First, navigate to your target directory and clone the repository. (Note: The Colab uses the original HKUNLP repository, but this uses your requested `xlang-ai` fork).
```bash
cd /home/user
git clone https://github.com/xlang-ai/instructor-embedding
cd instructor-embedding
```
### 2. Install Dependencies
It is highly recommended to set up a virtual environment before installing the dependencies to prevent conflicts with other Python packages on your system.
```bash
# Optional but recommended: Create and activate a virtual environment
python3 -m venv venv
source venv/bin/activate
# Install the requirements from the cloned repository
pip install -r requirements.txt
# Install the InstructorEmbedding package as done in the Colab
pip install InstructorEmbedding
```
### 3. Verify the Installation
To ensure everything is configured correctly, you can run a quick test script based on the exact implementation used in the reference Colab notebook. Create a file named `test_embedding.py` and run it:
```python
from InstructorEmbedding import INSTRUCTOR
# Initialize the model (downloads the weights on first run)
model = INSTRUCTOR('hkunlp/instructor-large')
# Prepare a text with its domain instruction
text_instruction_pairs = [
    {
        "instruction": "Represent the Science title:", 
        "text": "3D ActionSLAM: wearable person tracking in multi-floor environments"
    }
]
# Format for the model
texts_with_instructions = []
for pair in text_instruction_pairs:
    texts_with_instructions.append([pair["instruction"], pair["text"]])
# Calculate the embeddings
customized_embeddings = model.encode(texts_with_instructions)
print("Embedding successfully generated!")
print(f"Shape: {customized_embeddings.shape}")
print(f"Sample values: {customized_embeddings[:5]}")
```
Run the script using:
```bash
python test_embedding.py
```
If the script runs successfully and prints the embedding array, your environment is fully set up and ready for your word embedding tasks.
