        uses: actions/upload-pages-artifact@v4
        with:
          name: github-pages-3
          path: site

  deploy:
    name: Deploy verified dashboard
    needs: [collect_1, collect_2, collect_3]
    if: ${{ !cancelled() }}
    runs-on: ubuntu-latest
    timeout-minutes: 20
    environment:
      name: github-pages
      url: ${{ steps.deployment.outputs.page_url }}
    steps:
      - name: Select successful artifact
        id: select
        env:
          READY_1: ${{ needs.collect_1.outputs.ready }}
          READY_2: ${{ needs.collect_2.outputs.ready }}
          READY_3: ${{ needs.collect_3.outputs.ready }}
        run: |
          if [ "$READY_1" = "true" ]; then
            echo "artifact=github-pages-1" >> "$GITHUB_OUTPUT"
          elif [ "$READY_2" = "true" ]; then
            echo "artifact=github-pages-2" >> "$GITHUB_OUTPUT"
          elif [ "$READY_3" = "true" ]; then
            echo "artifact=github-pages-3" >> "$GITHUB_OUTPUT"
          else
            echo "All collection attempts failed; previous website retained."
            exit 1
          fi

      - name: Configure GitHub Pages
        uses: actions/configure-pages@v5

      - name: Deploy dashboard
        id: deployment
        uses: actions/deploy-pages@v4
        with:
          artifact_name: ${{ steps.select.outputs.artifact }}
