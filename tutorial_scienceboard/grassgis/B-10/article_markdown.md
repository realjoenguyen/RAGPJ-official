1. Double-click the layer `boundary_region@PERMANENT` in the `Layers` list located in the bottom-left pane.
2. In the vector properties dialog that appears, click the `Labels` tab.
3. Click the drop-down menu for `Name of column to be displayed as a label` and select the column corresponding to the province name.
4. Click the text box for `Font name` and type `Ubuntu:Bold`.
5. Click the drop-down menu for `Label horizontal justification` and select `center`.
6. Click the `OK` button at the bottom of the dialog.

**Alternative:**
Click the `Console` tab in the bottom-right notebook panel, check the table columns by running `v.info -c map=boundary_region`, and then run `d.vect map=boundary_region attribute_column=<the province column found> font=Ubuntu:Bold xref=center`.
