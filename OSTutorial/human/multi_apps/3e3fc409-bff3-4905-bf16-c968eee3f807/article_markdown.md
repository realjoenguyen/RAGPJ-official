### 1. Collect Top 30 Movies Data
1. In the opened **Google Chrome** tab, search for "IMDB Top 30 Movies."
2. Note the titles and ranks of the top 30 films.
3. Identify which of these were released **before 2024**.
---
### 2. Create the 'unseen_movies' Sheet
1. In **LibreOffice Calc**, click the **+** icon (Add Sheet) at the bottom left of the window.
2. Right-click the new tab (e.g., "Sheet2") and select **Rename Sheet...**.
3. Type `unseen_movies` and click **OK**.
4. Go back to the first sheet containing your records. Highlight the **header row**, copy it (**Ctrl + C**), then paste it into the first row of the `unseen_movies` sheet (**Ctrl + V**).
---
### 3. Filter and Add Unseen Movies
1. Compare the IMDB Top 30 list with your personal record in the first sheet.
2. For every movie on the IMDB Top 30 (released before 2024) that is **not** in your records:
* Enter the movie's details (Title, IMDB Rank, etc.) into the `unseen_movies` sheet under the correct headers.
---
### 4. Sort by IMDB Ranking
1. In the `unseen_movies` sheet, highlight all the data you entered, including the headers.
2. Go to the top menu and select **Data > Sort...**.
3. In the **Sort Criteria** tab:
* Set **Sort Key 1** to the column containing the **IMDB Ranking**.
* Select **Ascending** (since Rank 1 is higher than Rank 30).
4. In the **Options** tab:
* Ensure **Range contains column labels** is checked.
5. Click **OK**.
---
### 5. Finalize
1. Go to **File > Save** (or press **Ctrl + S**) to save the changes to `/home/user/Desktop/movies.xlsx`.