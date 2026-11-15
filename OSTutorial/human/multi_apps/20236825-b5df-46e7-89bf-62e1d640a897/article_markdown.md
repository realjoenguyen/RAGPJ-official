To complete your algorithm practice, follow these steps to implement the Bubble Sort logic, execute the script, and save your results.
### 1. Understand the Logic
Bubble Sort works by repeatedly stepping through the list, comparing adjacent elements, and swapping them if they are in the wrong order. This repeat pass continues until the list is sorted.
### 2. Edit `bubbleSort.py`
Open the `bubbleSort.py` file located on your Desktop and complete the `bubbleSort` function. Your code should look like this:
```python
def bubbleSort(arr):
    n = len(arr)
    # Traverse through all array elements
    for i in range(n):
        # Last i elements are already in place
        for j in range(0, n - i - 1):
            # Swap if the element found is greater than the next element
            if arr[j] > arr[j + 1]:
                arr[j], arr[j + 1] = arr[j + 1], arr[j]
    return arr
# Example usage (ensure your script calls the function and prints/returns the result)
if __name__ == "__main__":
    test_list =
    sorted_list = bubbleSort(test_list)
    print(sorted_list)
```
### 3. Generate the Output
To run the script and save the output to `res.txt` as requested, execute the following command in your terminal:
```bash
python3 ~/Desktop/bubbleSort.py > ~/Desktop/res.txt
```
---
### Verification
* **Check the File:** Ensure `res.txt` exists on your Desktop.
* **Verify Content:** Open `res.txt` to confirm it contains the sorted list (e.g., ``).
