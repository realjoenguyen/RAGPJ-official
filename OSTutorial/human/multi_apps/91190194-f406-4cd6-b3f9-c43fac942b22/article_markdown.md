To crop the top 20% of
`cola.png` and save it as `cropped.png` using GIMP from the command line, use the `-b` flag for batch processing with Script-Fu. Run the following command in your terminal: 
bash
```
gimp -i -b '(let* ((image (car (file-png-load RUN-NONINTERACTIVE "cola.png" "cola.png"))) (drawable (car (gimp-image-get-active-layer image))) (height (car (gimp-image-height image))) (new-height (* height 0.8)) (crop-height (- height new-height))) (gimp-image-crop image (car (gimp-image-width image)) new-height 0 0) (file-png-save RUN-NONINTERACTIVE image (car (gimp-image-get-active-layer image)) "cropped.png" "cropped.png" 0 9 0 0 0 0 0) (gimp-image-delete image))' -b '(gimp-quit 0)'
```
null
Copied to clipboard
**Explanation:** 
-   `-i`: Runs GIMP without a user interface.
-   `-b '...'`: Executes the provided Script-Fu command.
-   The script loads the image, calculates 80% of the height, crops it from the top (0,0), saves it as `cropped.png`, and quits.